"""Durable, read-only external Await and replayable same-session wakeups."""
from datetime import datetime, timezone
import logging
from threading import Event, Thread
from uuid import uuid4

from .github_delivery import REVIEW_AWAIT, observe_review, review_wait_target
from .run_events import read_observations, record_delivery
from .run_store import RunConflictError
from .session_binding import ControlDenied, require_current_turn, require_execution

LOG = logging.getLogger(__name__)
POLL_SECONDS = 15
WAKE_RETRY_SECONDS = 120


def _current(snapshot, task):
    return next((n for n in snapshot['definition']['tasks']
                 if snapshot['task_states'][n['id']] not in ('C', 'S')), {}).get('id') == task


def _owns(snapshot, op, state):
    control = snapshot['control']
    binding = control.get('binding') or {}
    claim = control['claims'].get(op['task_name']) or {}
    return (control.get('execution_allowed') is True and control.get('stop_revision') == op.get('stop_revision')
            and binding.get('binding_id') == op['binding_id'] and binding.get('session_id') == op['session_id']
            and claim.get('binding_id') == op['binding_id'] and claim.get('claim_id') == op['claim_id']
            and snapshot['task_states'].get(op['task_name']) == state and _current(snapshot, op['task_name']))


def external_candidate(snapshot, task):
    """Only a verified completion under the unchanged claim can request readback."""
    if not snapshot.get('control'):
        return None
    for row in reversed(snapshot['decisions']):
        if (row['kind'] == 'await_operation' and row.get('task_name') == task and row.get('delivery_id')
                and row.get('status') == 'finished' and _owns(snapshot, row, 'R')):
            return row
        if (row['kind'] == 'task_tool_finished' and row.get('task_name') == task and row.get('status') == 'ok'
                and row.get('tool_name') in ('evolis_multica_review_read', 'evolis_development_collaborate')):
            return None  # A later native read already collected this completion.
        if row['kind'] == 'external_operation_finished' and row['task_name'] == task and _owns(snapshot, row, 'R'):
            return row
    return None


class ExternalAwait:
    def __init__(self, binding, deliver, available, *, observe=observe_review):
        self.binding = binding
        self.store = binding.store
        self.deliver = deliver
        self.available = available
        self.observe = observe
        self.stopped = Event()
        self._local_attempts = {}

    def start(self, caller, task_name, request_call_id, *, turn_id):
        if not turn_id or not caller.session_key or not self.available():
            raise ControlDenied('External Await needs a live Hermes host and Evolis gateway injection consent.')
        run = self.binding.bound_run(caller)
        require_current_turn(self.store, run, turn_id)
        control = run['control']
        node = next((n for n in run['definition']['tasks'] if n['id'] == task_name), None)
        if (task_name != 'review' or node is None or not _current(run, task_name) or REVIEW_AWAIT not in node['task']['tools']):
            raise ControlDenied('The current Task does not declare Multica Review Await.')
        claim = (control['claims'].get(task_name) or {}).get('claim_id')
        require_execution(run, caller, task_id=task_name, claim_id=claim)
        binding = control['binding']
        if not claim or caller.session_key != binding['session_key']:
            raise ControlDenied('External Await requires the original claim and confirmed session route.')
        target = review_wait_target(self.binding.profile_root, run, task_name, claim, request_call_id)
        op = dict(kind='external_operation_started', operation_id=uuid4().hex, task_name=task_name,
                  binding_id=binding['binding_id'], claim_id=claim, session_id=binding['session_id'],
                  stop_revision=control.get('stop_revision'), origin_turn_id=turn_id,
                  status='waiting', provider='multica-review', target=target)
        if any(row['kind'] == 'external_operation_finished' and row.get('task_name') == task_name
               and row.get('target', {}).get('trigger_comment_id') == target['trigger_comment_id'] for row in run['decisions']):
            raise ControlDenied('The result was already returned. Read the same review, do not open another wait.')
        control['await'] = {'operation_id': op['operation_id']}
        self.store.commit(run['run_id'], expected_revision=run['revision'], task_states={task_name: 'Q'},
                          decision=op, control=control)
        return {'run_id': run['run_id'], 'task_name': task_name, 'operation_id': op['operation_id'],
                'task_state': 'Q', 'status': 'waiting', 'review_run_id': target['review_run_id']}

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
            try:
                self._reconcile(snapshot)
                self._wake(self.store.read(snapshot['run_id']))
            except (OSError, RunConflictError, ControlDenied, ValueError, KeyError) as exc:
                LOG.debug('External Await reconciliation deferred (%s)', type(exc).__name__)

    def _reconcile(self, snapshot):
        control = snapshot.get('control') or {}
        waiting = (control.get('await') or {}).get('operation_id')
        if not waiting or control.get('execution_allowed') is not True or control.get('session_ended'):
            return
        op = next((x for x in reversed(snapshot['decisions']) if x['kind'] == 'external_operation_started'
                   and x.get('operation_id') == waiting and x.get('provider') == 'multica-review'), None)
        if not op or not _owns(snapshot, op, 'Q'):
            return
        result = self.observe(self.binding.profile_root, snapshot, op['target'])
        if result is None or self.stopped.is_set() or not self.available():
            return
        # CAS against the exact revision that authorized the provider read.
        # The result, unchanged claim, R and durable wake ID publish together.
        fid = uuid4().hex
        finish = dict(op, kind='external_operation_finished', status='finished', result=result, delivery_id=fid)
        control.pop('await')
        self.store.commit(snapshot['run_id'], expected_revision=snapshot['revision'],
                          task_states={op['task_name']: 'R'}, decision=finish, control=control)

    def _wake(self, snapshot):
        from .continuation import _candidate, _message
        from .session_binding import Caller
        control = snapshot.get('control') or {}
        binding = control.get('binding') or {}
        if (not binding.get('session_key') or control.get('execution_allowed') is not True
                or not any(row.get('delivery_id') and row['kind'] in ('external_operation_finished', 'await_operation')
                           for row in snapshot['decisions'])):
            return
        caller = Caller(binding['session_id'], binding['session_key'])
        candidate, finish = _candidate(snapshot, caller)
        if not candidate or not finish or candidate['action'] not in ('external_review', 'child_result'):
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
               for e in read_observations(self.store, snapshot)):
            return
        now = datetime.now(timezone.utc).timestamp()
        # A Dashboard or another plugin host can see the same journal but lack
        # the original session route. Its refusal must not fence the real owner.
        self._local_attempts = {key: at for key, at in self._local_attempts.items()
                                if now - at < WAKE_RETRY_SECONDS}
        if did in self._local_attempts:
            return
        last = next((d for d in reversed(snapshot['decisions']) if d['kind'] == 'external_wake_attempt'
                     and d['delivery_id'] == did and d.get('status') == 'scheduled'), None)
        if last and now - last['at'] < WAKE_RETRY_SECONDS:
            return
        latest = self.store.read(snapshot['run_id'])
        if (self.stopped.is_set() or not self.available() or latest['revision'] != snapshot['revision']
                or _candidate(latest, caller)[0] != candidate):
            return
        self._local_attempts[did] = now
        scheduled = self.deliver(_message(did), session_key=binding['session_key']) is True
        facts = {'kind': 'external_wake_attempt', 'operation_id': finish['operation_id'], 'delivery_id': did,
                 'task_name': candidate['task_name'], 'at': now, 'status': 'scheduled' if scheduled else 'refused'}
        # Scheduling is not consumption. If the process dies before recording
        # this attempt, the original token is still safe to replay; consume is fenced.
        committed = self.store.commit(snapshot['run_id'], expected_revision=snapshot['revision'],
                                      task_states={}, decision=facts)
        if scheduled:
            record_delivery(self.store, committed, offer, 'delivery_accepted', finish['origin_turn_id'])
