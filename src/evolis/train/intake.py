"""Bind a current assembly preview to one native claim, never to a dispatch."""

import re
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from ..connectors.git.merge_train import changed_ranges  # noqa: TID252 - relocatable Hermes payload
from ..connectors.git.workspace import EVOLIS_REPO, WorkspaceError  # noqa: TID252 - relocatable Hermes payload
from ..connectors.multica.multica_intake import BINDING_IDENTITY, binding  # noqa: TID252 - relocatable Hermes payload
from ..core.run_store import RunStore  # noqa: TID252 - relocatable Hermes payload
from ..core.workflow import read_workflow_definition  # noqa: TID252 - relocatable Hermes payload
from ..storage.database import Database  # noqa: TID252 - relocatable Hermes payload
from ..storage.train_queue import QueueChanged, QueueStorage  # noqa: TID252 - relocatable Hermes payload
from ..workflows.merge_train import dispatch, sources  # noqa: TID252 - relocatable Hermes payload
from ..workflows.merge_train.fleet import Fleet  # noqa: TID252 - relocatable Hermes payload
from ..workflows.merge_train.planning import LineRange  # noqa: TID252 - relocatable Hermes payload
from ..workflows.merge_train.queue import ACTIONS_PACK_LIMIT  # noqa: TID252 - relocatable Hermes payload
from . import cancellation
from .graph import HEAT, PROMOTE, assembly, digest, project
from .tail import next_batch

__all__ = ['TASK', 'TOOL', 'WORKFLOW', 'delivery', 'execute', 'revalidate', 'success_gate', 'verify_sources']

WORKFLOW = 'evolis-train-pack'
TASK = 'pack-intake'
TOOL = 'train_pack_claim'
_MIN_CARS = 2
_ID = re.compile('[a-f0-9]{32}')
_FIELDS = {'target', 'queue_revision', 'ordered_source_run_ids', 'operation_id'}


def _request(args):
    ids = args.get('ordered_source_run_ids')
    if isinstance(ids, list) and len(ids) > ACTIONS_PACK_LIMIT:
        raise WorkspaceError('pack_capacity_exceeded')
    if (args.keys() != _FIELDS or args.get('target') != 'develop' or type(args.get('queue_revision')) is not int
            or not isinstance(ids, list) or len(ids) < _MIN_CARS
            or not all(isinstance(k, str) and _ID.fullmatch(k) for k in [*ids, args['operation_id']])
            or len(set(ids)) != len(ids)):
        raise WorkspaceError('invalid_pack_request')
    return ids


def _selection(storage, args, saved, *, replacing=None):
    ids = _request(args)
    record = storage.read(identity='train-operation:' + args['operation_id'])
    receipt = (record or {}).get('receipt', {})
    state = storage.snapshot(require_schema=True)
    revision = state['revision']
    holder = state.get('tail_holder')
    if holder and state['tail_selection'] != replacing:
        if holder != args['operation_id'] or not saved.get('tail'):
            raise WorkspaceError('tail_reserved')
        revision = saved['revision']
    elif saved.get('tail'):
        raise WorkspaceError('stale_tail')
    if (receipt.get('action') != 'preview' or receipt.get('status') != 'succeeded'
            or receipt.get('operation_id') != args['operation_id'] or receipt.get('committed_revision') != revision):
        raise WorkspaceError('stale_preview')
    queue = Fleet(storage).decode(state['queue'], state['inbox'])
    plan, index, slot, extra = next_batch(state, queue, saved)
    if (queue.revision != args['queue_revision'] or queue.state.paused
            or not plan.batches or tuple(ids) != plan.batches[0]):
        raise WorkspaceError('stale_batch')
    view = dict(revision=revision - 1, target='develop', target_epoch=state['epoch'],
                queue_revision=queue.revision, paused=False)
    rows = project(state['board']['nodes'], index, slot, paused=False)
    batches = assembly(rows, index, view, slot, queue.state.max_pack_size)
    if not batches or batches[0]['plan_id'] != receipt['resource_ref']:
        raise WorkspaceError('stale_plan')
    cars = batches[0]['cars']
    if [car['source_run_id'] for car in cars] != ids or any(car['no_pack'] for car in cars):
        raise WorkspaceError('incompatible_selection')
    pins = dict(revision=revision, plan_id=receipt['resource_ref'], cars=cars, **extra)
    return pins, rows, tuple(index[k] for k in ids)


def delivery(source, heat):
    if digest(source['definition']) != heat['definition_digest']:
        raise WorkspaceError('source_definition_changed')
    decision = next((d for d in reversed(source['decisions']) if d.get('kind') == 'checkout'
                     and d.get('task_name') == 'landing' and d.get('action') == 'success' and d.get('to') == 'S'), {})
    call = decision.get('metadata', {}).get('call_id')
    matches = [d for d in source['decisions'] if d.get('kind') == 'task_tool_finished' and d.get('call_id') == call]
    if not call or len(matches) != 1:
        raise WorkspaceError('missing_delivery_receipt')
    event = matches[0]
    scope = ('claim_id', 'binding_id', 'task_name')
    if (event.get('tool_name') != 'evolis_development_confirm_landing' or event.get('status') != 'ok'
            or event.get('late_after_stop') or event.get('late_after_takeover')
            or event.get('result', {}).get('ready') is not True
            or not all(decision.get(k) and event.get(k) == decision[k] for k in scope)):
        raise WorkspaceError('invalid_delivery_receipt')
    issue = binding(source) or {}
    if not all(isinstance(issue.get(k), str) and issue[k] for k in BINDING_IDENTITY):
        raise WorkspaceError('incomplete_source_binding')
    return {'source_run_id': source['run_id'], 'delivery_call_id': call, 'definition_digest': heat['definition_digest'],
            'binding_digest': digest({k: issue[k] for k in BINDING_IDENTITY}), 'receipt_digest': digest(event)}


def verify_sources(root, cars, rows, nodes):
    """Reopen each exact delivery and check its tag, range, landing history and target."""
    store = RunStore(root)
    by_id = {n['node_id']: n for n in rows}
    current = digest(asdict(read_workflow_definition(root, PROMOTE)))
    heats = {row['run_id']: row for row in rows if row['workflow_id'] == HEAT and row['run_id']}
    deliveries = []
    repo = sources.source_repository(root, tuple(node.run_id for node in nodes))
    for car, node in zip(cars, nodes, strict=True):
        intent = by_id[car['node_id']]
        source = store.read(node.run_id)
        issue = binding(source) or {}
        if (intent['workflow_id'] != PROMOTE or intent['definition_digest'] != current
                or set(source['task_states'].values()) != {'S'}
                or source['definition']['id'] != HEAT or source.get('execution_scope', {}).get('review_only')
                or issue.get('repository') != EVOLIS_REPO or issue.get('project_id') != intent['project_id']
                or issue.get('issue_id') != intent['issue_id']):
            raise WorkspaceError('source_scope_changed')
        deliveries.append(delivery(source, heats[node.run_id]))
        actual = tuple(LineRange(*span) for span in changed_ranges(repo, car['head_sha']))
        if node.pinned_car().changes != actual:
            raise WorkspaceError('source_pin_changed')
    return {'base_sha': dispatch.check_batch(root, nodes), 'deliveries': deliveries, 'workflow_digest': current}


def _owner(snapshot):
    control = snapshot['control']
    claim = control['claims'][TASK]
    return dict(pack_run_id=snapshot['run_id'], claim_id=claim['claim_id'],
                binding_id=control['binding']['binding_id'], stop_revision=control.get('stop_revision'))


def execute(root: Path, snapshot: dict[str, Any], _cwd: Path | None, tool: str,
            args: dict[str, Any], authorize: Callable[[], None]) -> dict[str, Any]:
    if (tool != TOOL or snapshot['definition']['id'] != WORKFLOW or snapshot.get('workspace')
            or (snapshot.get('execution_scope') or {}).get('review_only')):
        raise WorkspaceError('invalid_pack_context')
    storage = QueueStorage(Database.for_profile(root), 'develop')
    try:
        _request(args)
        previous = storage.read(identity='train-selection:' + args['operation_id'])
        selected = (previous or {}).get('selection', {})
        view = storage.snapshot(require_schema=True)
        prior = None if previous else view['tail_selection']
        if prior and not cancellation.cancelled_owner(root, prior):
            raise WorkspaceError('tail_reserved')
        pins, rows, nodes = _selection(storage, args, selected, replacing=prior)
        expected = {**args, **_owner(snapshot), **pins,
                    'repository': EVOLIS_REPO, 'definition_digest': digest(snapshot['definition'])}
        if previous:
            if any(selected.get(k) != v for k, v in expected.items()):
                raise WorkspaceError('selection_conflict')
        else:
            selected = {**expected, **verify_sources(root, pins['cars'], rows, nodes)}
            if 'tail' in pins and pins['tail']['base_sha'] != selected['base_sha']:
                raise WorkspaceError('stale_front_base')
        authorize()
        if prior:
            if not cancellation.reconcile(root, storage, view, prior['pack_run_id']):
                raise WorkspaceError('tail_reserved')
            authorize()
        return {'ready': True, 'selection': storage.claim_preview(selected)}
    except QueueChanged as exc:
        raise WorkspaceError('selection_changed') from exc


def _current(view, selection):
    if selection.get('tail'):
        return view['tail_holder'] == selection['operation_id']
    return view['revision'] == selection['revision']


def success_gate(root: Path, snapshot: dict[str, Any], task: str, claim: str,
                 metadata: dict[str, Any]) -> list[str]:
    if task != TASK:
        return []
    receipt = next((d for d in reversed(snapshot['decisions']) if d['kind'] == 'task_tool_finished'
                    and d.get('call_id') == metadata.get('call_id') and d.get('tool_name') == TOOL
                    and d.get('claim_id') == claim and d.get('status') == 'ok'), {})
    selection = receipt.get('result', {}).get('selection', {})
    if (not selection or selection.get('definition_digest') != digest(snapshot['definition'])
            or any(selection.get(k) != v for k, v in _owner(snapshot).items())):
        return ['missing_selection_receipt']
    try:
        revalidate(root, selection)
    except (OSError, ValueError, RuntimeError, KeyError, StopIteration):
        return ['unverified_selection']
    return []


def revalidate(root, selection):
    storage = QueueStorage(Database.for_profile(root), 'develop')
    args = {k: selection[k] for k in _FIELDS}
    pins, rows, nodes = _selection(storage, args, selection)
    live = verify_sources(root, pins['cars'], rows, nodes)
    view = storage.read(identity='train-selection:' + selection['operation_id'], detail=True)
    if (not isinstance(view, dict) or not (saved := view.get('record'))
            or saved['selection'] != selection or not _current(view, selection)
            or any(selection.get(k) != v for k, v in {**pins, **live}.items())):
        raise WorkspaceError('stale_selection')
