"""Project confirmed Run revisions onto the Profile's business event track."""

from hashlib import sha256
import json
import logging
import re

from .trajectory import TrajectoryStore

_LOG = logging.getLogger(__name__)


def fingerprint(name, content):
    data = json.dumps(content, sort_keys=True, ensure_ascii=True, separators=(',', ':')).encode('ascii')
    return f'{name}@sha256:{sha256(data).hexdigest()}'


def tags(snapshot, task_name=None):
    definition = snapshot['definition']
    result = {'workflow': fingerprint(definition['id'], definition)}
    node = next((item for item in definition['tasks'] if item['id'] == task_name), None)
    if node:
        result['task'] = fingerprint(task_name, node['task'])
        if node.get('prompt') is not None:
            result['prompt'] = fingerprint(task_name, node['prompt'])
    return result


def fingerprints(asset_tags, **versions):
    return {key: value for key in ('workflow', 'task', 'prompt', 'guide', 'system_guide', 'skill', 'model')
            if (value := versions.get(key, asset_tags.get(key)))}


def guide_fingerprint(node):
    # Match the committed Guide version exposed by SessionBinding._view.
    task = node['task']
    if not {'guide', 'title', 'tools'} <= task.keys():
        return None
    guide = '\n\n'.join(part for part in (task['guide'], node.get('prompt')) if part)
    data = json.dumps([node['id'], task['title'], guide, task['tools']], ensure_ascii=True).encode('ascii')
    return f'{node["id"]}@sha256:{sha256(data).hexdigest()}'


def claim_tags(snapshot):
    """Attribute an observation to an effective claim, not just an R row."""
    control = snapshot.get('control') or {}
    binding = control.get('binding') or {}
    binding_id = binding.get('binding_id')
    result = {'run_id': snapshot['run_id'], **tags(snapshot)}
    if not binding_id or control.get('execution_allowed') is not True:
        return result
    active = [(name, claim['claim_id']) for name, claim in (control.get('claims') or {}).items()
              if claim.get('claim_id') and claim.get('binding_id') == binding_id
              and snapshot['task_states'].get(name) in ('R', 'B', 'Q')]
    if len(active) == 1:
        name, claim_id = active[0]
        node = next((node for node in snapshot['definition']['tasks'] if node['id'] == name), None)
        if node is not None:
            result.update(tags(snapshot, name), claim_id=claim_id)
            result['fingerprints'] = fingerprints(result, guide=guide_fingerprint(node))
    return result


def structured_error(*, source=None, detail=None, timed_out=False):
    """Normalize host/receipt signals; never search arbitrary transcript text."""
    code = source.casefold().replace('-', '_') if isinstance(source, str) else ''
    message = detail.casefold().strip() if isinstance(detail, str) else ''
    if (code in ('guide_mismatch', 'stale_guide') or message.startswith('evolis controlled operations are paused until')):
        return 'guide_mismatch'
    if code in ('review_rejected', 'changes_requested', 'revision_required'):
        return 'review_rejected'
    if code in ('human_rejected', 'denied', 'deny', 'smart_deny'):
        return 'human_rejected'
    if (timed_out or code in ('timeout', 'timeout_error', 'timeouterror', 'timed_out', 'timeout_or_hang',
                              'apitimeouterror', 'deadline_exceeded')
            or re.match(r'^(?:command|process|request|operation) (?:timed out|timeout)\b', message)):
        return 'timeout_or_hang'
    if (code in ('control_denied', 'permissionerror', 'policy_denied', 'blocked')
            or message.startswith(('this session does not control the run', 'the task is not claimable',
                                  'the current task can use task tools', 'only the current task',
                                  'tool is not authorized', 'a confirmed main hermes session',
                                  'this session has no bound run', 'run execution is not permitted',
                                  'the task has no current claim', 'an effective claim is required'))):
        return 'control_denied'
    if (code in ('patch_conflict', 'patch_mismatch') or message.startswith((
            'old_string not found', 'old_string is not unique', 'patch does not apply',
            'patch failed:', 'patch conflict', 'could not find a match for', 'could not find the exact text'))):
        return 'patch_conflict'
    if (code in ('env_or_network', 'spawn', 'spawn_error', 'connectionerror', 'apiconnectionerror', 'network_error',
                 'filenotfounderror', 'ratelimit', 'ratelimiterror', 'serviceunavailableerror')
            or message.startswith(('connection refused', 'could not resolve host', 'network is unreachable',
                                   'command not found', 'no such file or directory'))):
        return 'env_or_network'
    return 'tool_exec_error' if code == 'tool_exec_error' else None


def receipt_error(record, result):
    """Read typed failure facts without interpreting user reasons or tool output."""
    for row in (record, result):
        kind = structured_error(source=row.get('error_kind'), timed_out=row.get('hermes_timed_out') is True)
        if kind:
            return kind
        for field in ('git_failure', 'multica_failure', 'experiment_failure'):
            failure = row.get(field)
            if isinstance(failure, dict) and (kind := structured_error(source=failure.get('kind'))):
                return kind
    return (structured_error(source=result.get('state'), detail=record.get('error'))
            or structured_error(detail=result.get('error')))


def short_label(value):
    # Labels, not prose or clipped error bodies. Never copy commands or prompts.
    return value if isinstance(value, str) and re.fullmatch(r'[\w./:@+-]{1,80}', value) else None


def version_label(value):
    """A compact display label, never an identity or an index key."""
    if not isinstance(value, str):
        return None
    name, _, digest = value.rpartition('@sha256:')
    if (label := short_label(name)) and re.fullmatch(r'[0-9a-f]{64}', digest):
        return f'{label}#{digest[:8]}'
    return short_label(value)


def _decision_session(snapshot, record, binding):
    recorded_binding = (record or {}).get('binding_id')
    if not recorded_binding or recorded_binding == binding.get('binding_id'):
        return binding.get('session_id')
    initial = snapshot.get('initial_binding') or {}
    if initial.get('binding_id') == recorded_binding:
        return initial.get('session_id')
    for row in reversed(snapshot.get('decisions', ())):
        if row.get('kind') == 'run_takeover' and row.get('binding_id') == recorded_binding:
            return row.get('session_id')
    # A late finish belongs to its admitted controller, not the new owner.
    # No matching saved generation: leave it unknown.
    return None


def _decision_turn(record):
    if not record:
        return None
    turn_id = record.get('turn_id')
    if turn_id is None and record.get('kind') in ('await_operation', 'external_operation_started',
                                                 'external_operation_finished'):
        return record.get('origin_turn_id')
    return turn_id


def record_revision(profile, snapshot, record=None):
    """Only published revisions are observed; telemetry cannot veto a Run commit."""
    run_id = snapshot['run_id']
    binding = (snapshot.get('control') or {}).get('binding') or {}
    revision = snapshot['revision']
    error_kind = None
    if record is None:
        kind, outcome, text = 'run.created', None, f'Run 创建：{snapshot["definition"]["id"]}'
        task_name = None
    else:
        task_name = record.get('task_name')
        task_label = short_label(task_name) or 'Task'
        source = record.get('kind', 'decision')
        kind = {'checkout': 'task.checkout', 'task_tool_started': 'task_tool.started',
                'task_tool_finished': 'task_tool.finished',
                'budget_guard_triggered': 'budget_guard_triggered'}.get(source, f'run.{source}')
        if source == 'checkout':
            outcome = {'S': 'ok', 'F': 'error', 'E': 'error', 'B': 'blocked'}.get(record.get('to'))
            action = short_label(record.get('action')) or 'checkout'
            text = f'{task_label}: {action} ({record.get("from", "?")} → {record.get("to", "?")})'
        else:
            status = record.get('status')
            outcome = status if status in ('ok', 'error', 'denied', 'blocked', 'interrupted') else None
            text = f'{short_label(record.get("tool_name")) or kind}: {outcome or "recorded"}'
        result = record.get('result')
        result = result if isinstance(result, dict) else {}
        # A committed block is a wait state, not a verifier or execution error.
        # Its human-supplied reason is not a structured error signal.
        if source != 'checkout' or outcome == 'error':
            error_kind = receipt_error(record, result)
        if not error_kind and outcome == 'error' and (
                source == 'task_tool_finished' or source == 'checkout' and record.get('to') == 'E'):
            # E is a verifier execution error; F is an adjudicated failure.
            error_kind = 'tool_exec_error'
    payload = {'revision': revision, 'task_states': snapshot['task_states']}
    if record is not None:
        payload['decision'] = {key: value for key, value in record.items()
                               if key not in ('dashboard_response', 'retry_form', 'interaction_result')}
    try:
        assets = tags(snapshot, task_name)
        node = next((node for node in snapshot['definition']['tasks'] if node['id'] == task_name), None)
        versions = fingerprints(assets, guide=guide_fingerprint(node) if node else None)
        labels = [label for key in ('workflow', 'task') if (label := version_label(assets.get(key)))]
        if labels:
            text += ' — ' + ' / '.join(labels)
        TrajectoryStore(profile).append(
            track='evolis', kind=kind, trajectory_id=run_id, run_id=run_id,
            session_id=_decision_session(snapshot, record, binding), turn_id=_decision_turn(record),
            claim_id=(record or {}).get('claim_id'),
            # Checkout's call ID is supplied by Hermes. A task_tool decision's
            # call_id is an Evolis operation UUID, not a host tool call ID.
            tool_call_id=(record or {}).get('call_id') if kind == 'task.checkout' else None,
            tool=(record or {}).get('tool_name'), outcome=outcome, error_kind=error_kind,
            observed_at=snapshot.get('created_at') if record is None else None,
            payload=payload, summary=text,
            fingerprints=versions, **assets,
        )
    except Exception:
        # Do not copy raw payloads or exception messages into operational logs.
        _LOG.warning('Could not record Evolis trajectory for Run %s revision %d.', run_id, revision)
