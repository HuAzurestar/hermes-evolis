"""Train details from committed state. History filters never affect the queue plan."""

from pathlib import Path
from typing import Literal

from evolis.gateway.train_sources import run_identity
from evolis.storage.database import Database
from evolis.storage.train_fleet import REPOSITORY, FleetRow, FleetStore
from evolis.workflows.merge_train.draft import Work, decode
from evolis.workflows.merge_train.fleet_control import entry

__all__ = ['overview']

_MAX_HISTORY = 100
_FINISHED = ('landed', 'ejected', 'replaced')


def _labels(root: Path, key: str, work: Work | None):
    if work:
        return work.issue.number, work.issue.title
    try:
        item = run_identity(root, key)
    except (ValueError, KeyError, TypeError, AttributeError, FileNotFoundError, NotADirectoryError):
        return None, None
    return item['number'] if item['number'] != key else None, item['title']


def _reason(node: dict, train: dict) -> str | None:
    if node['status'] in _FINISHED or node.get('automatic_stage'):
        return None
    if node['blocked_by']:
        return 'dependencies'
    if node['status'] == 'pending':
        return 'unbound' if node['placeholder'] else 'awaiting_delivery'
    if not train['target']:
        return 'target_required'
    if train['paused']:
        return 'paused'
    return 'target_busy' if train['target_busy'] and not train['reservation'] else None


def _train(root: Path, row: FleetRow, group: str, recent: list[dict]) -> dict:
    state = decode(row)
    train = entry(row, state)
    work = {w.current: w for w in state.work}
    counts: dict[str, int] = {}
    visible = []
    for node, original in zip(train['nodes'], state.nodes, strict=True):
        key = original.run_id
        draft = work.get(key)
        node['placeholder'] = original.placeholder
        reason = _reason(node, train)
        if reason:
            counts[reason] = counts.get(reason, 0) + 1
        bucket = 'history' if original.status in _FINISHED else 'active'
        if group not in (bucket, 'all'):
            continue
        number, title = _labels(root, key, draft)
        workflow = draft.workflow if draft else original.workflow_id
        single = state.no_pack or original.no_pack or row.target == 'main' or workflow == 'evolis-development'
        visible.append({**node, 'group': bucket, 'number': number, 'title': title, 'blocked_reason': reason,
                        'node_id': draft.node_id if draft else key, 'run_id': None if original.placeholder else key,
                        'workflow': workflow, 'after_node_ids': [work[k].node_id if k in work else k
                                                               for k in original.after],
                        'source': draft.issue.model_dump() if draft else None,
                        'effective_no_pack': single})
    return {**train, 'associations': [item.model_dump(mode='json') for item in state.associations],
            'nodes': visible, 'no_pack': state.no_pack, 'blockers': counts, 'recent': recent}


def overview(root: Path, *, train_id: str = '', group: Literal['active', 'history', 'all'] = 'active',
             limit: int = 10) -> dict:
    if group not in ('active', 'history', 'all') or type(limit) is not int or not 1 <= limit <= _MAX_HISTORY:
        raise ValueError('invalid_overview_filter')
    rows, recent = FleetStore(Database.for_profile(root)).overview(limit)
    return {'repository': REPOSITORY, 'trains': [_train(root, row, group, recent[row.train_id]) for row in rows
                                                if not train_id or row.train_id == train_id]}
