"""Project confirmed Run revisions onto the Profile's business event track."""

from hashlib import sha256
import json
import logging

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


def record_revision(profile, snapshot, record=None):
    """Only published revisions are observed; telemetry cannot veto a Run commit."""
    run_id = snapshot['run_id']
    binding = (snapshot.get('control') or {}).get('binding') or {}
    revision = snapshot['revision']
    if record is None:
        kind, outcome, text = 'run.created', None, f'Run 创建：{snapshot["definition"]["id"]}'
        task_name = None
    else:
        task_name = record.get('task_name')
        source = record.get('kind', 'decision')
        kind = {'checkout': 'task.checkout', 'task_tool_started': 'task_tool.started',
                'task_tool_finished': 'task_tool.finished'}.get(source, f'run.{source}')
        if source == 'checkout':
            outcome = {'S': 'ok', 'F': 'error', 'E': 'error', 'B': 'blocked'}.get(record.get('to'))
            text = f'{task_name}：{record.get("action", "checkout")}（{record.get("from", "?")} → {record.get("to", "?")}）'
        else:
            status = record.get('status')
            outcome = status if status in ('ok', 'error', 'denied', 'blocked', 'interrupted') else None
            text = f'{record.get("tool_name") or source}：{status or "已记录"}'
    payload = {'revision': revision, 'task_states': snapshot['task_states']}
    if record is not None:
        payload['decision'] = record
    try:
        TrajectoryStore(profile).append(
            track='evolis', kind=kind, trajectory_id=run_id, run_id=run_id,
            session_id=binding.get('session_id'), turn_id=(record or {}).get('turn_id'),
            tool=(record or {}).get('tool_name'), outcome=outcome,
            observed_at=snapshot.get('created_at') if record is None else None,
            payload=payload, summary=text, **tags(snapshot, task_name),
        )
    except Exception:
        # Do not copy raw payloads or exception messages into operational logs.
        _LOG.warning('Could not record Evolis trajectory for Run %s revision %d.', run_id, revision)
