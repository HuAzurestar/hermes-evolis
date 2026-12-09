"""Read-only trajectory metadata and safe, correlated wire views."""
from datetime import datetime
from operator import attrgetter

from evolis.contracts.dashboard import TrajectoryEvent, TrajectoryEventPage, TrajectoryNode, TrajectoryTreePage
from evolis.core.trajectory.index_activity import run_observations, run_tree
from evolis.core.trajectory.trajectory import OUTCOMES, TrajectoryStore
from evolis.core.trajectory.tree_index import turn_group_id

from .read_common import aware_time, page_window, read_cursor, safe_identifier, safe_text

__all__ = ['trajectory_events', 'trajectory_tree', 'task_label']

_LABELS = {
    'run.created': 'Run created', 'task.checkout': 'Checkout',
    'task_tool.started': 'Task tool started', 'task_tool.finished': 'Task tool finished',
    'turn.started': 'Turn started', 'turn.response': 'Assistant responded', 'turn.finished': 'Turn ended',
    'llm.request': 'Model request', 'llm.usage': 'Model response', 'llm.error': 'Model request failed',
    'tool.started': 'Tool called', 'tool.finished': 'Tool returned',
    'subagent.started': 'Subagent started', 'subagent.finished': 'Subagent ended',
    'child.span': 'Child execution', 'friction_detected': 'Friction detected',
    'host_approval_event': 'Host tool approval', 'human_decision': 'Human decision',
    'human_wait_span': 'Waiting for human input',
}


def task_label(value, known_tasks):
    task = value.rsplit('@', 1)[0] if isinstance(value, str) else None
    return safe_identifier(task) if task in known_tasks else None


def _event_rows(views, run_id, *, cursor=None, limit=-1):
    snapshot = views.queries.run_snapshot(run_id)  # Never expose trajectory for an unknown Run.
    store = TrajectoryStore(views.queries.root)
    for row in run_observations(store, run_id, cursor=cursor, limit=limit):
        if (at := aware_time(row['observed_at'])) is not None:
            yield row, task_label(row['task'], snapshot['task_states']), at


def _kind(kind):
    return safe_identifier(kind) or 'unknown'


def _label(kind):
    return _LABELS.get(_kind(kind), 'Recorded event')


def _count(value):
    return value if type(value) is int and 0 <= value <= 2**53 - 1 else None


def trajectory_events(views, run_id, params):
    resource = f'trajectory/events/{run_id}'
    limit = params.get('limit', 50)
    rows = _event_rows(views, run_id, cursor=read_cursor(views, resource, params), limit=limit + 1)
    events = [TrajectoryEvent(event_id=row['event_id'], node_id=row['event_id'], task_name=task,
                              track=row['track'], kind=_kind(row['kind']), occurred_at=at,
                              outcome=row['outcome'] if row['outcome'] in OUTCOMES else None,
                              turn_group=turn_group_id(run_id, row['session_id'], row['turn_id'], row['task']) or None,
                              provider=safe_text(row['provider']), model=safe_text(row['model']),
                              tool=safe_identifier(row['tool']), duration_ms=_count(row['duration_ms']),
                              input_tokens=_count(row['input_tokens']), output_tokens=_count(row['output_tokens']),
                              summary=_label(row['kind']))
              for row, task, at in rows]
    return TrajectoryEventPage(**page_window(views, resource, events, limit, identity=attrgetter('event_id')))


def trajectory_tree(views, run_id, params):
    resource = f'trajectory/tree/{run_id}'
    limit = params.get('limit', 50)
    snapshot = views.queries.run_snapshot(run_id)
    store = TrajectoryStore(views.queries.root)
    rows = run_tree(store, run_id, cursor=read_cursor(views, resource, params), limit=limit + 1)
    nodes = [TrajectoryNode(node_id=row.node_id, parent_id=row.parent_id or None,
                            task_name=task_label(row.task, snapshot['task_states']),
                            occurred_at=datetime.fromisoformat(row.observed_at),
                            label='Turn' if row.node_id != row.event_id else _label(row.kind), narration=None)
             for row in rows]
    return TrajectoryTreePage(**page_window(views, resource, nodes, limit, identity=attrgetter('node_id')))
