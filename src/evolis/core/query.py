"""Versioned JSON-compatible read models shared by CLI and local Web consumers."""

from collections.abc import Callable
from dataclasses import asdict
import json
from pathlib import Path
from typing import Any, cast

from ..connectors.multica.multica_intake import binding as multica_binding
from .ci_blocker import current_ci_blocker
from .continuation_alerts import STALLED_EVENTS, stalled_event, stalled_receipt
from .continuation_external import ReleaseResult, pending_release
from .continuation_recovery import HOST_APPROVAL, HOST_APPROVAL_LABELS, exhausted_model_retry
from .continuation_state import ExecutionObservation, GatewayObservationPort, StateReconciler, gateway_observation
from .run_events import read_delivery_observations, read_observations
from .run_store import RunStore
from .session_binding import terminal_state
from .workflow import list_task_ids, list_workflow_ids, read_task_definition, read_workflow_definition
from .work_budget import BUDGET_PAUSE, BUDGET_RESET


class QueryNotFound(LookupError):
    """A requested record does not exist, rather than a recorded failure."""


def _view(name: str, **fields: Any) -> dict[str, Any]:
    return {'schema': f'evolis.query.{name}/v1', **fields}


_CONTROL_LABELS = {'cancelled': '已废弃', 'completed': '已通过', 'failed': '验收失败', 'logged_out': '已登出（未绑定）',
                   'paused': '已暂停', 'session_ended': '会话已结束（待恢复/接管）',
                   'reconnect_required': '待重新连接'}
_ACTIVE_LABELS = {'P': '待认领', 'R': '执行中', 'Q': '等待委派', 'B': '等待输入', 'E': '执行异常'}
_EXECUTION_LABELS = {'paused_ghost': '执行暂停（无活跃租约）', 'stale_degraded': '宿主状态失效或降级',
                     'needs_human': '等待宿主审批'}


def _stalled_record(record: dict[str, Any], revision: int) -> dict[str, Any]:
    """Project only public alert facts, not claim identifiers or detector internals."""
    alert = record.get('stalled_alert')
    alert = cast('dict[str, Any]', alert) if isinstance(alert, dict) else {}
    task = alert.get('task_name', record.get('task_name'))
    at = alert.get('timestamp') or record.get('created_at') or record.get('observed_at')
    result: dict[str, Any] = dict(kind=record['kind'], revision=revision,
                                 task_name=task if isinstance(task, str) else None,
                                 observed_at=at if isinstance(at, str) else None)
    if record['kind'] == 'stalled_alert':
        turns = alert.get('consecutive_idle_turns')
        fingerprint = alert.get('fingerprint')
        reason = alert.get('reason')
        has_idle_turns = type(turns) is int and turns > 0
        if result['task_name'] and (has_idle_turns or reason in (
                'automation_budget_exhausted', HOST_APPROVAL, BUDGET_PAUSE)):
            result['stalled_alert'] = dict(task_name=task,
                                           timestamp=result['observed_at'],
                                           **({'consecutive_idle_turns': turns} if has_idle_turns else {}),
                                           **({'fingerprint': fingerprint} if isinstance(fingerprint, str) else {}))
            if reason in ('heat_approval_not_requested', 'host_approval_timeout', 'ci_not_triggered',
                          'automation_budget_exhausted', HOST_APPROVAL, BUDGET_PAUSE):
                result['stalled_alert']['reason'] = reason
            outcome = alert.get('outcome')
            if reason == HOST_APPROVAL and isinstance(outcome, str) and outcome in HOST_APPROVAL_LABELS:
                result['stalled_alert'].update(outcome=outcome, executed=False, fresh_permission_required=True)
    return result


def _current_stalled_alert(run: dict[str, Any], task: str | None, reason: str) -> dict[str, Any] | None:
    if task is None or run['task_states'][task] not in ('P', 'R'):
        return None
    control: dict[str, Any] = run.get('control') or {}
    claims: dict[str, dict[str, Any]] = control.get('claims') or {}
    claim = claims.get(task) or {}
    binding: dict[str, Any] = control.get('binding') or {}
    scope: dict[str, Any] = dict(claim_id=claim.get('claim_id'), binding_id=binding.get('binding_id'),
                                 stop_revision=control.get('stop_revision'))
    decisions: list[dict[str, Any]] = run['decisions']
    if current := stalled_receipt(decisions, task, scope):
        revision, row = current
        if alert := _stalled_record(row, revision).get('stalled_alert'):
            if reason == 'host_approval_pending' and alert.get('reason') == HOST_APPROVAL:
                return None  # Mask the expired request, never clear its receipt on read.
            return {**alert, 'revision': revision}
    if control.get('session_ended'):
        return None
    if suspended := exhausted_model_retry(run, dict(task_name=task, **scope)):
        # Project the existing suspension, rather than committing an alert that would revoke manual retry.
        return dict(task_name=task, reason='model_retry_exhausted', timestamp=suspended.get('observed_at'),
                    revision=decisions.index(suspended) + 1)
    return None


def run_is_stalled(summary: dict[str, Any]) -> bool:
    """Use diagnostic state, not a localized badge, for activity projections."""
    return bool(summary.get('stalled_alert') or summary.get('wait_cause'))


def _wait_label(reason: str, control: str, outcome: str) -> str | None:
    if reason == 'host_approval_pending':
        return '等待宿主审批'
    if reason == HOST_APPROVAL:
        return HOST_APPROVAL_LABELS.get(outcome, '等待宿主审批恢复')
    ended = control == 'session_ended'
    if reason == 'outstanding_operation' and ended:
        return '等待外部结果 · 会话已结束'
    labels = {'external_result_unconsumed': '外部结果已到（待消费）',
              'external_result_pending_readback': '外部结果已到（待核实）'}
    if reason in labels:
        return labels[reason] + (' · 会话已结束' if ended else '')
    return None


def _release_receipt(root: Path, result: ReleaseResult) -> tuple[ReleaseResult, bool] | None:
    # Bounded lookup, not a scan of every hook for every Run on the list path.
    try:
        rows = read_delivery_observations(root, result.run_id, result.snapshot_revision, result.delivery_id)
        if not result.consumed(rows):
            return result, False
        earlier = read_delivery_observations(root, result.run_id, result.revision - 1, result.delivery_id)
        return result, not result.consumed(earlier)
    except (OSError, ValueError):
        return None  # Cannot establish consumption; do not infer recovery.


def _summary(run: dict[str, Any], observation: ExecutionObservation | None, root: Path) -> dict[str, Any]:
    states: dict[str, str] = run['task_states']
    tasks: list[dict[str, Any]] = run['definition']['tasks']
    active = next((node['id'] for node in tasks if states[node['id']] not in ('C', 'S')), None)
    control: dict[str, Any] = run.get('control') or {}
    binding: dict[str, Any] = control.get('binding') or {}
    state = states[active] if active is not None else 'S'
    result = pending_release(run, active) if active and state == 'R' else None
    receipt = _release_receipt(root, result) if result else None
    execution = StateReconciler.project(run, observation, delivery=receipt)
    control_state = terminal_state(run)
    if control_state is None:
        if not binding:
            control_state = 'logged_out'
        elif control.get('execution_allowed') is False:
            control_state = 'paused'
        elif control.get('session_ended'):
            control_state = 'session_ended'
        elif not binding.get('session_key') or control.get('execution_allowed') is not True:
            control_state = 'reconnect_required'
        else:
            control_state = 'active'
    stalled_alert = _current_stalled_alert(run, active, execution.reason)
    wait_cause = current_ci_blocker(run, active)
    if label := _wait_label(execution.reason, control_state, (stalled_alert or {}).get('outcome', '')):
        display_status = label
    elif control_state == 'active':
        display_status = ('等待人工恢复' if execution.reason == BUDGET_PAUSE else
                          'Stalled' if stalled_alert or wait_cause else
                          _EXECUTION_LABELS.get(execution.state, _ACTIVE_LABELS['R']) if state == 'R' else
                          _ACTIVE_LABELS.get(state, state))
    else:
        display_status = _CONTROL_LABELS[control_state]
    clarify_status = None
    if state == 'B':
        from ..surfaces.dashboard.dashboard_clarify import pending_clarify
        if pending := pending_clarify(run):
            clarify_status = '待审批' if pending[1] else '待确认'
    return dict(run_id=run['run_id'], workflow_id=run['definition']['id'],
                revision=run['revision'], state=state,
                created_at=run.get('created_at'), current_task=active, task_states=states,
                session_id=binding.get('session_id'), control_state=control_state, display_status=display_status,
                execution_allowed=control.get('execution_allowed'), execution_state=execution.state,
                execution_reason=execution.reason,
                **({'execution_observed_until': observation.expires_at.isoformat()}
                   if execution.reason == 'execution_lease' and observation and observation.expires_at else {}),
                **({'execution_diagnostic': observation.diagnostic}
                   if execution.reason == 'host_degraded' and observation and observation.diagnostic else {}),
                **({'waiting_operation_id': cast('dict[str, Any]', control.get('await') or {}).get('operation_id')}
                   if state == 'Q' else {}),
                **({'clarify_status': clarify_status} if clarify_status else {}),
                **({'wait_cause': wait_cause} if wait_cause else {}),
                **({'stalled_alert': stalled_alert} if stalled_alert else {}),
                **({'summary': run['summary']} if 'summary' in run else {}))


_PRIVATE_DECISION_FIELDS = frozenset((
    'retry_form', 'dashboard_response', 'interaction_result', 'stalled_alert_cleared', 'host_approval_wait_retained'))
_BUDGET_RESET_FIELDS = ('kind', 'task_name', 'source', 'observed_at')


def _decisions(run: dict[str, Any], task_name: str | None = None) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = run['decisions']
    decisions: list[dict[str, Any]] = []
    for revision, record in enumerate(records, 1):
        if record.get('kind') in STALLED_EVENTS:
            decision = _stalled_record(record, revision)
        elif record.get('kind') == BUDGET_RESET:
            decision = {key: record[key] for key in _BUDGET_RESET_FIELDS if key in record} | {'revision': revision}
        else:
            decision = {**{k: v for k, v in record.items() if k not in _PRIVATE_DECISION_FIELDS}, 'revision': revision}
            if clear := stalled_event(record):
                decision['stalled_alert_cleared'] = _stalled_record(clear, revision)
        if task_name is None or decision.get('task_name') == task_name:
            decisions.append(decision)
    return decisions


_RUN_EVENT_KINDS = frozenset(('checkout', 'route_refresh', 'logout', 'session_ended', 'run_stop', 'run_resume',
                              'run_takeover', 'run_unblock', 'run_cancel', BUDGET_RESET))
_TOOL_EVENT_KINDS = frozenset(('task_tool_started', 'task_tool_finished'))
_TOOL_EVENT_FIELDS = ('call_id', 'turn_id', 'tool_name', 'status', 'late_after_stop', 'late_after_takeover')
_CLARIFY_EVENTS = frozenset(('clarify_wait', 'clarify_resolved', 'clarify_result'))
_CLARIFY_EVENT_FIELDS = ('call_id', 'turn_id', 'request_id', 'from', 'to', 'outcome', 'reason')


class Queries:
    """Read a Profile without host configuration, locks or any writer calls."""

    def __init__(self, profile_root: str | Path, *,
                 state_observer: Callable[[dict[str, Any]], ExecutionObservation | None] | None = None,
                 gateway: GatewayObservationPort | None = None):
        """Use trusted read-only observations when supplied; offline by default."""
        self.root = Path(profile_root).expanduser().resolve()
        self.store = RunStore(self.root)
        self.state_observer = state_observer
        self.gateway = gateway

    def _summary(self, run: dict[str, Any]) -> dict[str, Any]:
        observation = self.state_observer(run) if self.state_observer is not None else None
        if observation is None and self.gateway is not None:
            observation = gateway_observation(run, self.gateway)
        return _summary(run, observation, self.root)

    def workflow_list(self):
        return _view('workflow_list', workflows=list_workflow_ids(self.root))

    def workflow_show(self, workflow_id):
        # Normalize dataclass tuples exactly like the Run definition projection.
        definition = read_workflow_definition(self.root, workflow_id)
        data = asdict(definition)
        if data['workspace'] is None:
            data.pop('workspace')  # Match the frozen non-Git v1 definition shape.
        return _view('workflow', definition=json.loads(json.dumps(data)),
                     capability_check='not_performed')

    def run_list(self):
        return _view('run_list', runs=[{**self._summary(run), 'updated_at': run['updated_at']}
                                       for run in cast('list[dict[str, Any]]',
                                                       self.store.list_runs(include_updated_at=True))])

    def task_card_list(self):
        return _view('task_card_list', task_cards=list_task_ids(self.root))

    def task_card_show(self, task_id):
        return _view('task_card', task_id=task_id, definition=asdict(read_task_definition(self.root, task_id)),
                     capability_check='not_performed')

    def run_snapshot(self, run_id: str) -> dict[str, Any]:
        """Legacy local CLI output, not the versioned Web read model."""
        try:
            return cast('dict[str, Any]', self.store.read(run_id))
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise QueryNotFound(f'Run {run_id} not found') from exc

    def run_show(self, run_id):
        return self._run_view(self.run_snapshot(run_id))

    def _run_view(self, run: dict[str, Any]) -> dict[str, Any]:
        workspace: dict[str, Any] = run.get('workspace') or {}
        issue = multica_binding(run)
        return _view('run', **self._summary(run), definition=run['definition'], decisions=_decisions(run),
                     base_sha=workspace.get('base_sha'), **({'multica_issue': issue} if issue else {}))

    @staticmethod
    def _task(run: dict[str, Any], task_name: str) -> dict[str, Any]:
        tasks: list[dict[str, Any]] = run['definition']['tasks']
        for task in tasks:
            if task['id'] == task_name:
                return task
        raise QueryNotFound(f'Task {task_name!r} not found in Run {run["run_id"]}')

    def task_show(self, run_id: str, task_name: str):
        return self._task_view(self.run_snapshot(run_id), task_name)

    def _task_view(self, run: dict[str, Any], task_name: str):
        task = self._task(run, task_name)
        decisions = _decisions(run, task_name)
        latest = decisions[-1] if decisions else None
        checkouts = [item for item in reversed(decisions) if item.get('kind') == 'checkout']
        last_checkout = next((item for item in checkouts if not (item.get('missing') or item.get('error'))), None)
        submission = next((item for item in checkouts if item.get('action') != 'claim'), None)
        evidence_record = next((item for item in reversed(decisions) if item.get('kind') == 'checkout_evidence'), None)
        state = run['task_states'][task_name]
        summary = (f'{state} · {last_checkout["action"]} ({last_checkout["from"]} → {last_checkout["to"]})'
                   if last_checkout else f'{state} · no Checkout recorded')
        return _view('task', run_id=run['run_id'], revision=run['revision'], task_name=task_name,
                     state=state, definition=task, summary=summary, latest_decision=latest,
                     submission_revision=submission['revision'] if submission else None,
                     metadata=submission.get('metadata') if submission else None,
                     evidence=submission.get('evidence') if submission else None,
                     recorded_evidence=({key: evidence_record[key] for key in ('revision', 'evidence')}
                                        if evidence_record else None),
                     decisions=decisions)

    def run_detail(self, run_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """Pair a Run with its timeline from one committed Run snapshot."""
        run = self.run_snapshot(run_id)
        return self._run_view(run), self._events_view(run)

    def run_detail_with(self, run_id: str, project: Any) -> tuple[dict[str, Any], dict[str, Any], Any]:
        """Add a server-side projection without rereading or exporting the snapshot."""
        run = self.run_snapshot(run_id)
        return self._run_view(run), self._events_view(run), project(run)

    def task_detail(self, run_id: str, task_name: str):
        """Pair a Task with its timeline from one committed Run snapshot."""
        run = self.run_snapshot(run_id)
        return self._task_view(run, task_name), self._events_view(run, task_name)

    def events(self, run_id: str, task_name: str | None = None):
        run = self.run_snapshot(run_id)
        if task_name is not None:
            self._task(run, task_name)
        return self._events_view(run, task_name)

    def _events_view(self, run: dict[str, Any], task_name: str | None = None) -> dict[str, Any]:
        events = []
        if initial := run.get('initial_binding'):
            events.append({'source': 'evolis', 'kind': 'bind', 'revision': 0, 'task_name': None,
                           'observed_at': None, **initial})
        decisions = _decisions(run)
        clears: list[dict[str, Any]] = [row['stalled_alert_cleared'] for row in decisions
                                       if 'stalled_alert_cleared' in row]
        for decision in decisions + clears:
            kind = decision.get('kind')
            if kind in _RUN_EVENT_KINDS or kind in STALLED_EVENTS:
                details = decision
            elif kind in _TOOL_EVENT_KINDS:
                # A committed tool fact is not a host Hook or a Checkout verdict.
                # Raw results, paths, error bodies and authority IDs are not timeline fields.
                details = {key: decision[key] for key in _TOOL_EVENT_FIELDS if key in decision}
            elif kind in _CLARIFY_EVENTS:
                details = {key: decision[key] for key in _CLARIFY_EVENT_FIELDS if key in decision}
            elif kind == 'human_reply_resumed':
                details = {key: decision[key] for key in ('turn_id', 'blocked_call_id', 'from', 'to')}
            elif kind == 'run_abort_wait':
                keys = ('source', 'operation_id', 'from', 'to', 'status', 'reason', 'provider', 'remote_outcome')
                details = {key: decision[key] for key in keys if key in decision}
            elif kind in ('await_operation', 'external_operation_started', 'external_operation_finished',
                          'external_wake_attempt', 'await_late', 'delivery_write_intent'):
                keys = ('operation_id', 'delivery_id', 'status', 'provider', 'tool_name', 'call_id', 'retry_of',
                        'session_id', 'channel', 'reason', 'backoff_seconds', 'next_retry_at')
                details = {key: decision[key] for key in keys if key in decision}
            else:
                continue
            events.append({'source': 'evolis', 'kind': kind,
                           'revision': decision['revision'], 'task_name': decision.get('task_name'),
                           'observed_at': decision.get('observed_at'), 'decision': details})
        # Only correlate by the observed binding, turn and tool call ID. In
        # particular, never attribute a late result to a newly running Task.
        starts = {}
        for hook in read_observations(self.store, run):
            if hook['kind'] != 'hook':
                events.append(hook)
                continue
            key = tuple(hook.get(k) for k in ('binding_id', 'turn_id', 'tool_call_id'))
            if all(part and part != 'unknown' for part in key):
                if hook['hook'] == 'pre_tool_call':
                    starts[key] = hook['task_name'] if key not in starts else None
                if hook['hook'] == 'post_tool_call':
                    hook['task_name'] = starts.get(key)
            elif hook['hook'] == 'post_tool_call':
                hook['task_name'] = None
            events.append(hook)
        events.sort(key=lambda event: event['revision'])  # Stable: decision before observations of that revision.
        if task_name is not None:
            events = [event for event in events if event['task_name'] == task_name]
        return _view('events', run_id=run['run_id'], revision=run['revision'], task_name=task_name, events=events)
