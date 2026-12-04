"""Read-only trajectory metadata and safe, correlated wire views."""
import hashlib
import json
from collections import defaultdict
from operator import attrgetter

from evolis.contracts.dashboard import TrajectoryEvent, TrajectoryEventPage, TrajectoryNode, TrajectoryTreePage
from evolis.core.trajectory.trajectory import OUTCOMES, TRACKS, TrajectoryStore

from .read_common import aware_time, page_items, safe_identifier

__all__ = ['trajectory_events', 'trajectory_tree', 'observations', 'task_label']

_LABELS = {
    'run.created': 'Run created', 'task.checkout': 'Checkout',
    'task_tool.started': 'Task tool started', 'task_tool.finished': 'Task tool finished',
    'turn.started': 'Turn started', 'turn.response': 'Assistant responded', 'turn.finished': 'Turn ended',
    'llm.request': 'Model request', 'llm.usage': 'Model response', 'llm.error': 'Model request failed',
    'tool.started': 'Tool called', 'tool.finished': 'Tool returned',
    'subagent.started': 'Subagent started', 'subagent.finished': 'Subagent ended',
    'child.span': 'Child execution', 'friction_detected': 'Friction detected',
}
_METADATA = ('event_id', 'run_id', 'session_id', 'turn_id', 'task', 'track', 'kind', 'outcome',
             'observed_at', 'model', 'agent_runtime', 'checkout_action', 'error_kind',
             'error_class', 'friction_code', 'subtype', 'revision', 'wait_cause')


def observations(views, *, run_id=None, since=None, until=None):
    # The legacy indexed query can repair its SQLite index. On GET read only
    # complete, published JSONL lines instead; never resolve payload references.
    for row in TrajectoryStore(views.queries.root).published_events():
        if run_id is not None and row.get('run_id') != run_id:
            continue
        at = aware_time(row.get('observed_at'))
        if at is not None and (since is None or since <= at) and (until is None or at < until):
            metadata = {key: row.get(key) for key in _METADATA}
            payload = row.get('payload')
            if row.get('track') == 'evolis' and isinstance(payload, dict):
                revision = payload.get('revision')
                if type(revision) is int:
                    metadata['revision'] = revision
            yield metadata | {'observed_at': at}


def task_label(row, known_tasks):
    value = row.get('task')
    task = value.rsplit('@', 1)[0] if isinstance(value, str) else None
    return safe_identifier(task) if task in known_tasks else None


def _event_rows(views, run_id):
    snapshot = views.queries.run_snapshot(run_id)  # Never expose trajectory for an unknown Run.
    rows = []
    for row in observations(views, run_id=run_id):
        if not safe_identifier(row['event_id'], pattern=r'[a-f0-9]{32}') or row['track'] not in TRACKS:
            continue
        task = task_label(row, snapshot['task_states'])
        rows.append((row, task))
    return sorted(rows, key=lambda pair: (pair[0]['observed_at'], pair[0]['event_id']))


def _group(row, task):
    session, turn = row['session_id'], row['turn_id']
    if all(isinstance(item, str) and item and item not in ('unknown', '[REDACTED]') for item in (session, turn)):
        raw = json.dumps([row['run_id'], task, session, turn]).encode()
        return 'turn-' + hashlib.sha256(raw).hexdigest()
    return None


def _kind(row):
    return safe_identifier(row['kind']) or 'unknown'


def _label(row):
    return _LABELS.get(_kind(row), 'Recorded event')


def trajectory_events(views, run_id, params):
    events = [TrajectoryEvent(event_id=row['event_id'], node_id=row['event_id'], task_name=task,
                              track=row['track'], kind=_kind(row), occurred_at=row['observed_at'],
                              outcome=row['outcome'] if row['outcome'] in OUTCOMES else None, summary=_label(row))
              for row, task in _event_rows(views, run_id)]
    return TrajectoryEventPage(**page_items(views, f'trajectory/events/{run_id}', events, params,
                                            identity=attrgetter('event_id')))


def trajectory_tree(views, run_id, params):
    groups = defaultdict(list)
    nodes = []
    for row, task in _event_rows(views, run_id):
        parent = _group(row, task)
        node = TrajectoryNode(node_id=row['event_id'], parent_id=parent, task_name=task,
                              occurred_at=row['observed_at'], label=_label(row), narration=None)
        if parent is None:
            nodes.append(node)
        else:
            groups[parent].append(node)
    for parent, children in groups.items():
        first = children[0]
        nodes.append(TrajectoryNode(node_id=parent, parent_id=None, task_name=first.task_name,
                                    occurred_at=first.occurred_at, label='Turn', narration=None))
    nodes.sort(key=lambda node: (node.occurred_at, node.node_id))
    ordered = [item for root in nodes for item in (root, *groups.get(root.node_id, ()))]
    return TrajectoryTreePage(**page_items(views, f'trajectory/tree/{run_id}', ordered, params,
                                           identity=attrgetter('node_id')))
