"""Durable, read-only external Await and replayable same-session wakeups."""
from datetime import datetime, timezone
from dataclasses import dataclass, replace
from functools import partial
from hashlib import sha256
import json
import logging
import math
from threading import Event, Thread
from typing import Callable
from uuid import uuid4

from ...connectors.github.github_delivery import REVIEW_AWAIT, observe_review, review_wait_target
from ...connectors.multica import multica_intake, multica_integration  # noqa: TID252 - relocatable Hermes payload
from ...core.config.environment import environment_value
from ...core import run_events
from ...core.run_store import RunConflictError
from ...core.session_binding import ControlDenied, require_current_turn, require_execution, terminal_state

LOG = logging.getLogger(__name__)
POLL_SECONDS = 15
WAKE_RETRY_SECONDS = 120
WAKE_MAX_SECONDS = 3600
ROLE_HEARTBEAT_SECONDS = 900
_ROLE_EVENTS = frozenset(('done', 'blocked', 'help_requested', 'authorization_requested', 'abnormal_terminal', 'heartbeat'))
_INTERIM_EVENTS = _ROLE_EVENTS - {'done', 'abnormal_terminal'}
MATH_ROLE_AWAIT = 'evolis_math_role_await'
MATH_ROLES = {'lean': 'evolis_math_lean', 'writer': 'evolis_math_writer', 'pdf-builder': 'evolis_math_pdf_builder'}


@dataclass(frozen=True)
class Observer:
    tool: str
    target: Callable
    observe: Callable
    readback: tuple
    action: str = 'external_review'
    identity: str = 'trigger_comment_id'

    def read_result(self, receipt, finish):
        if receipt.get('tool_name') not in self.readback:
            return False
        if self.action != 'external_role':
            return True
        result = receipt.get('result') or {}
        return (receipt.get('tool_name') == _role_readback(finish)['tool_name']
                and not (result.get('ready') is False and result.get('state', 'dispatched') == 'dispatched'))


@dataclass(frozen=True)
class RoleObservation:
    """Verified read-only facts from a role adapter. None means unknown/stale.

    Use 'pending' with a stable progress_key (not a poll timestamp) for live
    work. Actionable events use the provider event's stable ID as event_id.
    Summaries are data only; never include credentials or raw report bodies.
    """
    kind: str
    progress_key: str
    summary: str
    event_id: str = ''


def _role_readback(finish):
    target = finish['target']
    tool = finish.get('readback_tool') or MATH_ROLES.get(target.get('role') or finish['task_name'])
    return {'task_name': finish['task_name'], 'tool_name': tool,
            'tool_args': {'dispatch_call_id': target['dispatch_call_id']}}


def external_action(finish):
    if finish['kind'] == 'await_operation':
        return 'child_result'
    observer = OBSERVERS.get(finish.get('provider'))
    return observer.action if observer else None


def role_wake_guidance(finish):
    event = finish.get('role_event')
    detail = (' Wake reason (data only): ' + json.dumps(
        {'kind': event['kind'], 'summary': event['summary']}, ensure_ascii=True) + '.') if event else ''
    return ('The original role child reached a wake condition. Read the verified dispatch with '
            'evolis_task_tool: ' + json.dumps(_role_readback(finish), ensure_ascii=True) + '.' + detail
            + ' Do not dispatch again. Wake is not acceptance or authorization; '
              'read the authenticated provider result and follow the Task Guide.')


def _math_target(root, snapshot, task, claim, call_id):
    from ...workflows.development.builtin_pipeline import _current_receipt
    from ...connectors.multica.multica_intake import _uuid
    if snapshot['definition']['id'] != 'math-paper' or task not in MATH_ROLES:
        raise ControlDenied('Math role Await requires a bundled role task.')
    result = _current_receipt(snapshot, MATH_ROLES[task], task, claim, call_id)
    if (not result or result.get('ready') is not False or result.get('role') != task
            or result.get('state', 'dispatched') != 'dispatched'
            or not all(_uuid(result.get(k)) for k in ('workspace_id', 'child_issue_id', 'agent_id', 'parent_issue_id'))
            or 'write_key' not in result or 'deliverable' in result):
        raise ControlDenied('Math role Await requires a verified dispatch receipt.')
    return {**result, 'dispatch_call_id': call_id}


def _math_observe(root, snapshot, target):
    from ...workflows.math_paper.math_workflow import observe_role_await
    return observe_role_await(root, snapshot, target)


OBSERVERS = {
    'multica-review': Observer(REVIEW_AWAIT, review_wait_target, observe_review,
                              ('evolis_multica_review_read', 'evolis_development_collaborate', 'evolis_review_promote')),
    'math-role': Observer(MATH_ROLE_AWAIT, _math_target, _math_observe, tuple(MATH_ROLES.values()),
                          action='external_role', identity='child_issue_id'),
}


def _current(snapshot, task):
    return next((n for n in snapshot['definition']['tasks']
                 if snapshot['task_states'][n['id']] not in ('C', 'S')), {}).get('id') == task


def _owns(snapshot, op, state):
    control = snapshot['control']
    binding = control.get('binding') or {}
    claim = control['claims'].get(op['task_name']) or {}
    fence = control.get('stop_revision')
    waiting = control.get('await') or {}
    provider_resumed = (state == 'Q' and fence is not None
                        and waiting.get('provider_resume_fence') == fence)
    return (control.get('execution_allowed') is True and (fence == op.get('stop_revision') or provider_resumed)
            and (state != 'Q' or waiting.get('operation_id') == op.get('operation_id'))
            and binding.get('binding_id') == op['binding_id'] and binding.get('session_id') == op['session_id']
            and claim.get('binding_id') == op['binding_id'] and claim.get('claim_id') == op['claim_id']
            and snapshot['task_states'].get(op['task_name']) == state and _current(snapshot, op['task_name']))


def external_candidate(snapshot, task):
    """Only a verified completion under the unchanged claim can request readback."""
    if not snapshot.get('control'):
        return None
    for index in range(len(snapshot['decisions']) - 1, -1, -1):
        row = snapshot['decisions'][index]
        if (row['kind'] == 'await_operation' and row.get('task_name') == task and row.get('delivery_id')
                and row.get('status') == 'finished' and _owns(snapshot, row, 'R')):
            return row
        if row['kind'] == 'external_operation_finished' and row['task_name'] == task and _owns(snapshot, row, 'R'):
            observer = OBSERVERS.get(row.get('provider'))
            if not observer or any(d['kind'] == 'task_tool_finished' and d.get('task_name') == task
                                  and d.get('binding_id') == row['binding_id'] and d.get('claim_id') == row['claim_id']
                                  and d.get('status') == 'ok' and not d.get('late_after_stop')
                                  and not d.get('late_after_takeover') and observer.read_result(d, row)
                                  for d in snapshot['decisions'][index + 1:]):
                return None
            return row
    return None


def resume_profile_session(root, session_id, message, *, config_store=None):
    from .external_wake_cli import resume_local_session
    if config_store is None:
        return resume_local_session(root, session_id, message)
    pinned = config_store.pin()
    return resume_local_session(root, session_id, message, enabled=pinned.settings.allow_local_cli_wake,
                                legacy_override=pinned.sources['allow_local_cli_wake'] == 'env')


class ExternalAwait:
    def __init__(self, binding, deliver, available, *, observe=observe_review, observers=None,
                 resume=None, clock=None, transport_scope=None, role_heartbeat_seconds=None):
        self.binding = binding
        self.store = binding.store
        self.deliver = deliver
        self.available = available
        self.observers = dict(OBSERVERS if observers is None else observers)
        if observe is not observe_review:
            self.observers['multica-review'] = replace(OBSERVERS['multica-review'], observe=observe)
        self.resume = resume or partial(resume_profile_session, config_store=binding.config)
        self.clock = clock or (lambda: datetime.now(timezone.utc).timestamp())
        if role_heartbeat_seconds is None:
            try:
                role_heartbeat_seconds = float(
                    environment_value('EVOLIS_ROLE_HEARTBEAT_SECONDS', ROLE_HEARTBEAT_SECONDS))
                if not math.isfinite(role_heartbeat_seconds) or role_heartbeat_seconds < 0:
                    raise ValueError
            except ValueError:
                role_heartbeat_seconds = ROLE_HEARTBEAT_SECONDS
        self.role_heartbeat_seconds = role_heartbeat_seconds
        self.transport_scope = transport_scope
        self.stopped = Event()
        self._local_attempts = {}

    def _wait(self, run, caller, task_name, turn_id, provider, target, *, rearm=False):
        if not turn_id or not caller.session_key or not self.available():
            raise ControlDenied('External Await needs a live Hermes host and Evolis gateway injection consent.')
        require_current_turn(self.store, run, turn_id)
        control = run['control']
        node = next((n for n in run['definition']['tasks'] if n['id'] == task_name), None)
        observer = self.observers[provider]
        if node is None or not _current(run, task_name) or observer.tool not in node['task']['tools']:
            raise ControlDenied('The current Task does not declare this External Await.')
        claim = (control['claims'].get(task_name) or {}).get('claim_id')
        require_execution(run, caller, task_id=task_name, claim_id=claim)
        binding = control['binding']
        if not claim or caller.session_key != binding['session_key']:
            raise ControlDenied('External Await requires the original claim and confirmed session route.')
        op: dict = dict(kind='external_operation_started', operation_id=uuid4().hex, task_name=task_name,
                  binding_id=binding['binding_id'], claim_id=claim, session_id=binding['session_id'],
                  stop_revision=control.get('stop_revision'), origin_turn_id=turn_id,
                  status='waiting', provider=provider, target=target, started_at=self.clock())
        returned = self._returned(run, op, observer.identity)
        if returned and not (rearm and _owns(run, returned[-1], 'R')
                             and returned[-1]['target'] == target
                             and all(d.get('role_event', {}).get('kind') in _INTERIM_EVENTS for d in returned)):
            raise ControlDenied('The result was already returned. '
                                'Read the original result without starting another wait.')
        if provider == 'multica-review':
            issue = multica_intake.binding(run) or (run.get('execution_scope') or {}).get('issue')
            if issue_url := multica_integration.bound_issue_url(self.binding.profile_root, issue, target):
                op['issue_url'] = issue_url  # Display metadata is not part of the provider identity.
        return op, {**control, 'await': {'operation_id': op['operation_id']}}

    @staticmethod
    def _returned(run, op, identity):
        return [d for d in run['decisions'] if d['kind'] == 'external_operation_finished'
                and (d.get('task_name'), d.get('provider')) == (op['task_name'], op['provider'])
                and d.get('target', {}).get(identity) == op['target'][identity]]

    def start(self, caller, task_name, request_call_id, *, turn_id):
        run = self.binding.bound_run(caller)
        claim = (run['control']['claims'].get(task_name) or {}).get('claim_id')
        target = self.observers['multica-review'].target(self.binding.profile_root, run, task_name, claim,
                                                       request_call_id)
        op, control = self._wait(run, caller, task_name, turn_id, 'multica-review', target)
        self.store.commit(run['run_id'], expected_revision=run['revision'], task_states={task_name: 'Q'},
                          decision=op, control=control)
        return {'run_id': run['run_id'], 'task_name': task_name, 'operation_id': op['operation_id'],
                'task_state': 'Q', 'status': 'waiting', 'review_run_id': target['review_run_id']}

    def promotion_dispatch_wait(self, snapshot, caller, receipt, turn_id):
        if (receipt.get('status') != 'ok' or not turn_id or not caller.session_key or not self.available()
                or receipt.get('result', {}).get('state') not in ('review_in_progress', 'review_run_unconfirmed')):
            return None
        pending = {**snapshot, 'decisions': [*snapshot['decisions'], receipt]}
        target = self.observers['multica-review'].target(self.binding.profile_root, pending, 'review',
                                                       receipt['claim_id'], receipt['call_id'])
        return self._wait(pending, caller, 'review', turn_id, 'multica-review', target)

    def math_dispatch_wait(self, snapshot, caller, receipt, turn_id, *, dispatch_call_id=None):
        """Prepare Q atomically with the dispatch or pending readback receipt."""
        task = receipt['task_name']
        if (snapshot['definition']['id'] != 'math-paper' or receipt.get('tool_name') != MATH_ROLES.get(task)
                or MATH_ROLE_AWAIT not in next((n['task']['tools'] for n in snapshot['definition']['tasks']
                                               if n['id'] == task), ())
                or not turn_id or not caller.session_key
                or receipt.get('status') != 'ok' or receipt.get('result', {}).get('ready') is not False
                or not self.available()):
            return None
        state = receipt['result'].get('state', 'dispatched')
        if dispatch_call_id is None and (state != 'dispatched' or not receipt['result'].get('child_issue_id')):
            return None
        if dispatch_call_id is not None and state not in ('pending', 'awaiting_direct_run',
                                                          'awaiting_continuation', 'awaiting_child_done'):
            return None
        if dispatch_call_id is not None:
            latest_wait = next((d for d in reversed(snapshot['decisions']) if d['kind'] in (
                'external_operation_started', 'external_operation_finished') and d.get('provider') == 'math-role'
                and d.get('task_name') == task and d.get('target', {}).get('dispatch_call_id') == dispatch_call_id), {})
            if (latest_wait.get('kind') != 'external_operation_finished'
                    or latest_wait.get('role_event', {}).get('kind') not in _INTERIM_EVENTS):
                return None
        pending = {**snapshot, 'decisions': [*snapshot['decisions'], receipt]}
        target = self.observers['math-role'].target(self.binding.profile_root, pending, task,
                                                   receipt['claim_id'], dispatch_call_id or receipt['call_id'])
        if receipt['result'].get('child_issue_id') != target['child_issue_id']:
            return None
        op, control = self._wait(pending, caller, task, turn_id, 'math-role', target,
                                 rearm=dispatch_call_id is not None)
        op['readback_tool'] = receipt['tool_name']
        return op, control

    def _role_event(self, snapshot, op, observer, observed):
        """Journal progress without waking; return a new actionable event only once."""
        returned = self._returned(snapshot, op, observer.identity)
        if isinstance(observed, dict):
            # Legacy adapters return a completion payload or None, never a poll sample.
            return (observed, None) if observed else None
        if (not isinstance(observed, RoleObservation) or observed.kind == 'heartbeat'
                or observed.kind not in (_ROLE_EVENTS | {'pending'})
                or not isinstance(observed.progress_key, str) or not 0 < len(observed.progress_key) <= 1024
                or not isinstance(observed.summary, str) or not 0 < len(observed.summary) <= 500
                or not observed.summary.isprintable()):
            return None

        now = self.clock()
        kind = observed.kind
        progress = sha256(observed.progress_key.encode('utf-8')).hexdigest()
        if kind == 'pending':
            previous = next((d for d in reversed(snapshot['decisions']) if d['kind'] == 'external_role_progress'
                             and d['operation_id'] == op['operation_id']), None)
            if previous is None or previous['progress_key'] != progress:
                # A legacy wait without a start time gets a baseline at its first verified poll.
                self.store.commit(snapshot['run_id'], expected_revision=snapshot['revision'], task_states={},
                                  decision={'kind': 'external_role_progress', 'task_name': op['task_name'],
                                            'operation_id': op['operation_id'], 'progress_key': progress,
                                            'at': now})
                return None
            since = max(previous['at'], op.get('started_at', previous['at']))
            if not self.role_heartbeat_seconds or now - since < self.role_heartbeat_seconds:
                return None
            kind, key = 'heartbeat', progress
        else:
            if not isinstance(observed.event_id, str) or not 0 < len(observed.event_id) <= 1024:
                return None
            key = sha256(observed.event_id.encode('utf-8')).hexdigest()
        if any((d.get('role_event', {}).get('kind'), d.get('role_event', {}).get('key')) == (kind, key)
               for d in returned):
            return None
        event = {'kind': kind, 'key': key, 'summary': observed.summary}
        return ({'status': kind, 'summary': observed.summary}, event)

    def close(self):
        self.stopped.set()

    def supervise(self):
        def worker():
            while not self.stopped.wait(POLL_SECONDS):
                try:
                    if self.available():
                        self.sweep()
                except Exception as exc:
                    LOG.warning('External Await sweep failed (%s)', type(exc).__name__)
        Thread(target=worker, daemon=True, name='evolis-external-await').start()

    def sweep(self):
        """Resume original waits after reload/restart. This path never dispatches a review."""
        if self.stopped.is_set() or not self.available():
            return
        for snapshot in self.store.list_runs():
            if self.stopped.is_set():
                break
            if terminal_state(snapshot) == 'cancelled':
                continue
            try:
                self._reconcile(snapshot)
                self._wake(self.store.read(snapshot['run_id']))
            except (OSError, RunConflictError, ControlDenied, ValueError, KeyError) as exc:
                LOG.debug('External Await reconciliation deferred (%s)', type(exc).__name__)

    def _reconcile(self, snapshot):
        from ...core.continuation import detached_local
        control = snapshot.get('control') or {}
        waiting = (control.get('await') or {}).get('operation_id')
        if (not waiting or control.get('execution_allowed') is not True
                or (control.get('session_ended') and not detached_local(control))):
            return
        op = next((x for x in reversed(snapshot['decisions']) if x['kind'] == 'external_operation_started'
                   and x.get('operation_id') == waiting), None)
        if not op or not _owns(snapshot, op, 'Q'):
            return
        observer = self.observers.get(op.get('provider'))
        if not observer:
            return
        result = observer.observe(self.binding.profile_root, snapshot, op['target'])
        if result is None or self.stopped.is_set() or not self.available():
            return
        event = None
        if observer.action == 'external_role':
            observed = self._role_event(snapshot, op, observer, result)
            if observed is None:
                return
            result, event = observed
        # CAS against the exact revision that authorized the provider read.
        # The result, unchanged claim, R and durable wake ID publish together.
        fid = uuid4().hex
        finish = dict(op, kind='external_operation_finished', status='finished', result=result, delivery_id=fid,
                      stop_revision=control.get('stop_revision'))
        if event is not None:
            finish['role_event'] = event
        control.pop('await')
        self.store.commit(snapshot['run_id'], expected_revision=snapshot['revision'],
                          task_states={op['task_name']: 'R'}, decision=finish, control=control)

    def _wake(self, snapshot):
        from ...core.continuation import _candidate, _message, detached_local
        from ...core.session_binding import Caller, is_local_route
        control = snapshot.get('control') or {}
        binding = control.get('binding') or {}
        offline = detached_local(control)
        if ((not binding.get('session_key') and not offline) or control.get('execution_allowed') is not True
                or not any(row.get('delivery_id') and row['kind'] in ('external_operation_finished', 'await_operation')
                           for row in snapshot['decisions'])):
            return
        caller = Caller(binding['session_id'], binding['session_key'])
        candidate, finish = _candidate(snapshot, caller, detached_external=offline)
        if not candidate or not finish or candidate['action'] not in ('external_review', 'external_role', 'child_result'):
            return
        # A retired smoke policy or changed connection must not wake an old
        # Run into a different delivery target. Uses committed receipts only.
        if candidate['action'] == 'external_review':
            initial_target = review_wait_target(self.binding.profile_root, snapshot, candidate['task_name'],
                                                candidate['claim_id'], finish['target']['request_call_id'])
            if initial_target != finish['target']:
                return
        did = finish['delivery_id']
        offer = {'candidate': candidate, 'delivery_id': did}
        if any(e.get('delivery_id') == did and e['kind'] == 'delivery_consumed'
               for e in run_events.read_observations(self.store, snapshot)):
            return
        now = self.clock()
        # A refusal by one transport must not suppress a different host that
        # can reach the session. Only explicitly identified transports share
        # their retry deadlines across supervisor restarts.
        scope = self.transport_scope() if self.transport_scope else None
        key = (did, binding['session_id'], scope)
        self._local_attempts = {key: entry for key, entry in self._local_attempts.items()
                                if now - entry[0] < WAKE_MAX_SECONDS}
        retry_at, previous_delay = self._local_attempts.get(key, (0, 0))
        if now < retry_at:
            return
        last = next((d for d in reversed(snapshot['decisions']) if d['kind'] == 'external_wake_attempt'
                     and d['delivery_id'] == did), None)
        if last and last.get('status') == 'scheduled' and now - last['at'] < WAKE_RETRY_SECONDS:
            return
        scoped_last = last if not scope else next(
            (d for d in reversed(snapshot['decisions']) if d['kind'] == 'external_wake_attempt'
             and d['delivery_id'] == did and d.get('session_id') == binding['session_id']
             and d.get('transport_scope') == scope), None)
        if scoped_last and scoped_last.get('status') == 'refused' and scoped_last.get('session_id') == binding['session_id']:
            deadline = scoped_last.get('next_retry_at')
            if scope and type(deadline) in (int, float) and now < deadline <= now + WAKE_MAX_SECONDS:
                return
            before = scoped_last.get('backoff_seconds', 0)
            if type(before) is int:
                previous_delay = min(WAKE_MAX_SECONDS, max(previous_delay, before))
        latest = self.store.read(snapshot['run_id'])
        if (self.stopped.is_set() or not self.available() or latest['revision'] != snapshot['revision']
                or _candidate(latest, caller, detached_external=offline)[0] != candidate):
            return
        message = _message(did)
        failure = None
        scheduled = False
        if not offline:
            try:
                scheduled = self.deliver(message, session_key=binding['session_key']) is True
            except Exception:
                failure = 'native_injection_error'
        channel = 'cli_resume' if offline else 'native'
        if not scheduled and failure is None:
            failure = 'detached_local_session' if offline else 'native_refused'
            if offline or is_local_route(binding['session_key']):
                current = self.store.read(snapshot['run_id'])
                if (not self.stopped.is_set() and self.available() and current['revision'] == snapshot['revision']
                        and _candidate(current, caller, run_events.read_observations(self.store, current),
                                       detached_external=offline)[0] == candidate):
                    fallback = self.resume(self.binding.profile_root, binding['session_id'], message)
                    if fallback.get('reason') != 'disabled' and fallback.get('status') not in ('disabled', 'not_local'):
                        channel = 'cli_resume'
                        # CLI zero alone is not delivery. Only the original
                        # continuation consumption receipt proves it ran.
                        current = self.store.read(snapshot['run_id'])
                        scheduled = any(e['kind'] == 'delivery_consumed' and e.get('delivery_id') == did
                                        for e in run_events.read_observations(self.store, current))
                        failure = None if scheduled else fallback.get('reason', 'cli_resume_refused')
        now = self.clock()
        delay = WAKE_RETRY_SECONDS if scheduled else min(WAKE_MAX_SECONDS, max(WAKE_RETRY_SECONDS, previous_delay * 2))
        self._local_attempts[key] = (now + delay, delay)
        facts = {'kind': 'external_wake_attempt', 'operation_id': finish['operation_id'], 'delivery_id': did,
                 'task_name': candidate['task_name'], 'session_id': binding['session_id'], 'at': now,
                 'provider': finish.get('provider'), 'channel': channel,
                 'status': 'scheduled' if scheduled else 'refused', 'reason': failure,
                 'backoff_seconds': delay, 'next_retry_at': now + delay}
        if scope:
            facts['transport_scope'] = scope
        # Legacy/unidentified transports deduplicate repeated capped refusals.
        # Identified transports persist the new bounded deadline even at the cap.
        if not scope and not scheduled and last and all(last.get(key) == facts[key]
                                          for key in ('session_id', 'status', 'channel', 'reason', 'backoff_seconds')):
            return
        # Scheduling is not consumption. If the process dies before recording
        # this attempt, the original token is still safe to replay; consume is fenced.
        # The CLI turn (or a competing native turn) can update the Run while
        # delivery is in progress. These are historical diagnostics only.
        for _ in range(4):
            current = self.store.read(snapshot['run_id'])
            previous = next((d for d in reversed(current['decisions']) if d['kind'] == 'external_wake_attempt'
                             and d['delivery_id'] == did), None)
            if previous != last:
                break
            try:
                committed = self.store.commit(snapshot['run_id'], expected_revision=current['revision'],
                                              task_states={}, decision=facts)
                if scheduled and channel == 'native':
                    run_events.record_delivery(self.store, committed, offer, 'delivery_accepted', finish['origin_turn_id'])
                break
            except RunConflictError:
                continue
