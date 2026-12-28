"""Advance at most one durable native train transition per wake."""
from dataclasses import replace
from uuid import UUID, uuid4

from evolis.adapters.hermes.gateway_bridge import GatewayBridge
from evolis.connectors.multica.multica_intake import binding
from evolis.contracts.train_board import AssemblyPreview, BindDelivery, DeclareWorkflow
from evolis.core.run_store import RunStore
from evolis.core.session_binding import terminal_state
from evolis.storage.train_dispatch import DispatchIndex
from evolis.storage.train_fleet import FleetStore
from evolis.storage.train_queue import QueueChanged
from evolis.surfaces.train_board import TrainBoard
from evolis.train.graph import HEAT, PROMOTE, digest
from evolis.train.intake import WORKFLOW
from evolis.workflows.merge_train import draft
from evolis.workflows.merge_train.dispatch import check_batch, release_terminal, reserve_dispatch
from evolis.workflows.merge_train.pack_service import pack_local

__all__ = ['advance_train']


def _eligible(root, row, native):
    state = draft.decode(row)
    plan = draft.plan(row, state)
    if state.paused or not plan.batches:
        return None
    ids = plan.batches[0]
    if row.legacy and row.dispatch and row.dispatch['phase'] == 'released' and (
            [c['run_id'] for c in row.dispatch['sources']] == list(ids)):
        return None
    if native.plan.ready and (not row.legacy or tuple(native.plan.batches[0]) != ids):
        return None
    index = {node.run_id: node for node in state.nodes}
    nodes = tuple(index[key] for key in ids)
    try:
        if not (binding(RunStore(root).read(ids[0])) or {}).get('issue_url'):
            return None
        return state, nodes, check_batch(root, nodes)
    except (OSError, ValueError, KeyError, QueueChanged):
        return None


def _claim(root, fleet, store, prior, rows):
    native = fleet.read()
    if native.state.paused or native.deferred:
        return
    for row in rows:
        if row.target != 'develop' or row.target_busy:
            continue
        ready = _eligible(root, row, native)
        if not ready:
            continue
        state, nodes, base = ready
        ids = [node.run_id for node in nodes]
        queue = None
        if not row.legacy:
            queue = _mirror(fleet, native, row, state, nodes)
            if queue is None:
                continue
        job = dict(active=True, operation=uuid4().hex, ids=list(ids), base=base, stage='prepare')
        store.advance(prior, row, job, queue=queue)
        return


def _mirror(fleet, native, row, state, nodes):
    ids = tuple(n.run_id for n in nodes)
    existing = {node.run_id for node in native.state.nodes}
    if existing.intersection(ids) or len(ids) > native.state.max_pack_size:
        return None
    landed = {n.run_id for n in state.nodes if n.status == 'landed'}
    if any(k not in landed for n in nodes for k in n.after if k not in ids):
        return None
    cars = tuple(replace(n, after=tuple(k for k in n.after if k in ids),
                         no_pack=n.no_pack or state.no_pack) for n in nodes)
    merged = replace(native.state, nodes=(*native.state.nodes, *cars))
    payload = draft.encode(replace(row, legacy=True), merged)
    if fleet.decode((native.revision, payload), {}).plan.batches[:1] != (ids,):
        return None
    return native.revision, payload


def _apply(board, model, *, key=None, **args):
    command = model.model_validate(dict(expected_revision=board.view['revision'],
                                        idempotency_key=key or str(uuid4()), **args))
    return board.apply(command, actor='daemon')


def _preview(root, ids):
    for key in ids:
        issue = binding(RunStore(root).read(key)) or {}
        scope = dict(project_id=issue['project_id'], issue_id=issue['issue_id'])
        board = TrainBoard(root)
        heat = next((n for n in board.nodes if n['workflow_id'] == HEAT and n['run_id'] == key), None)
        if not heat:
            # Reuse only this operation's own declaration after an interrupted bind.
            identity = digest(['auto-heat', key])
            pending = next((n for n in board.nodes if n['workflow_id'] == HEAT
                            and n['issue_id'] == issue['issue_id']), None)
            if pending:
                op = digest(['daemon', str(UUID(identity[:32]))])[:32]
                previous = board.storage.read(identity='train-operation:' + op)
                if not previous or previous['receipt']['resource_ref'] != pending['node_id']:
                    raise QueueChanged('conflicting_heat')
                heat_id = pending['node_id']
            else:
                heat_id = _apply(board, DeclareWorkflow, action='declare', workflow_id=HEAT,
                                 key=str(UUID(identity[:32])), after=[], **scope)['resource_ref']
            board = TrainBoard(root)
            _apply(board, BindDelivery, action='bind', node_id=heat_id, generation=1, run_id=key)
            board = TrainBoard(root)
        else:
            heat_id = heat['node_id']
        if not any(n['workflow_id'] == PROMOTE and heat_id in n['after'] for n in board.nodes):
            _apply(board, DeclareWorkflow, action='declare', workflow_id=PROMOTE, after=[heat_id], **scope)
    board = TrainBoard(root)
    plan = board.assembly()
    batch = plan['batches'][0]
    if [c['source_run_id'] for c in batch['cars']] != ids:
        raise QueueChanged('native_plan_changed')
    pins = [{k: c[k] for k in ('node_id', 'generation')} for c in batch['cars']]
    receipt = _apply(board, AssemblyPreview, action='preview', expected_target_epoch=plan['target_epoch'],
                     ordered_nodes=pins, plan_id=batch['plan_id'])
    return dict(target='develop', operation_id=receipt['operation_id'], ordered_source_run_ids=ids,
                queue_revision=plan['queue_revision'])


def _launch(root, store, row, job, request):
    workflow = WORKFLOW if job['stage'] == 'launch_pack' else PROMOTE
    bridge = GatewayBridge(root)
    operation = digest([job['operation'], workflow])[:32]
    session = bridge.create_handoff_session(run_id=operation, revision=0)
    if session.get('status') != 'ready':
        raise QueueChanged('gateway_unavailable')
    # Write ahead of submission. An uncertain response is read back, never retried as a new Run.
    waiting = store.advance(job, row, dict(job, stage='pack' if workflow == WORKFLOW else 'promotion',
                                           session=session['session_id'], admission='unknown'))
    result = bridge.submit_train(session['session_id'], workflow=workflow, request=request, operation=operation)
    store.advance(waiting, row, dict(waiting, admission=result['status']))


def _prepare(root, fleet, store, row, job):
    view = fleet.read()
    ids = tuple(job['ids'])
    if any(n.run_id in ids and n.status == 'ejected' for n in view.state.nodes):
        _finish(fleet, store, row, job, failed=True)
        return
    if view.state.paused or view.plan.batches[:1] != (ids,):
        raise QueueChanged('native_plan_changed')
    if len(ids) == 1:
        pack = pack_local(root, fleet, view.revision, ids, background=True)
        if not pack.preparation.result.candidate:
            raise QueueChanged('no_candidate')
        store.advance(job, row, dict(job, pack_id=pack.pack_id, stage='reserve'))
    else:
        request = _preview(root, job['ids'])
        store.advance(job, row, dict(job, request=request, stage='launch_pack'))


def _pack_result(root, fleet, store, row, job):
    operation = job['request']['operation_id']
    selected = fleet.storage.read(identity='train-selection:' + operation)
    if not selected:
        return
    selection = selected['selection']
    if selection['ordered_source_run_ids'] != job['ids']:
        raise QueueChanged('selection_changed')
    key = selection['pack_run_id']
    if not job.get('pack_run_id'):
        store.advance(job, row, dict(job, pack_run_id=key))
        return
    run = RunStore(root).read(key)
    handoff = fleet.storage.read(identity='train-handoff:' + key)
    if key != job['pack_run_id'] or run['definition']['id'] != WORKFLOW:
        raise QueueChanged('pack_owner_changed')
    if terminal_state(run) in ('failed', 'cancelled'):
        _finish(fleet, store, row, job, failed=True)
    elif handoff and handoff['operation_id'] == operation and set(run['task_states'].values()) == {'S'}:
        store.advance(job, row, dict(job, stage='reserve', pack_id=handoff['pack_id']))


def _finish(fleet, store, row, job, *, failed):
    view = fleet.read()
    native = {n.run_id: n for n in view.state.nodes}
    if failed:
        pending = tuple(k for k in job['ids'] if native[k].status in ('pending', 'completed'))
        if pending:
            fleet.eject_batch(view.revision, pending, background=True)
            return
        if any(native[k].status != 'ejected' for k in job['ids']):
            raise QueueChanged('ambiguous_landing')
    state = draft.decode(row)
    result = []
    for original in state.nodes:
        node = original
        if node.run_id in job['ids']:
            proof = native[node.run_id]
            if node.car != proof.car:
                raise QueueChanged('source_changed')
            if failed:
                node = replace(node, status='ejected')
            else:
                if (proof.status != 'landed' or not proof.landing_sha
                        or proof.promotion_run_id != job.get('promotion_run_id')):
                    raise QueueChanged('missing_landing_receipt')
                node = replace(node, status='landed', landing_sha=proof.landing_sha,
                               promotion_run_id=proof.promotion_run_id)
        result.append(node)
    updated = replace(state, nodes=tuple(result))
    draft.plan(row, updated)
    store.advance(job, row, dict(job, active=False, stage='failed' if failed else 'landed', failed=failed),
                  payload=draft.encode(row, updated))


def _promotion(root, fleet, store, row, job):
    current = DispatchIndex(fleet.storage.database).last_dispatch('develop')
    if (not current or current['pack_id'] != job['pack_id']
            or [s['run_id'] for s in current['sources']] != job['ids']):
        raise QueueChanged('dispatch_changed')
    owner = current.get('promotion_run_id')
    if owner and not job.get('promotion_run_id'):
        store.advance(job, row, dict(job, promotion_run_id=owner, stage='promotion'))
    elif owner != job.get('promotion_run_id'):
        raise QueueChanged('promotion_changed')
    elif current['phase'] in ('completed', 'released'):
        _finish(fleet, store, row, job, failed=current['phase'] != 'completed')
    elif owner and current['phase'] == 'pending_promotion':
        if terminal_state(RunStore(root).read(owner)) in ('cancelled', 'failed'):
            release_terminal(root, fleet, current['queue_revision'], job['pack_id'])
    elif job['stage'] == 'launch_promotion' and current['phase'] == 'pending_promotion':
        source = job['ids'][0]
        issue = binding(RunStore(root).read(source)) or {}
        request = dict(issue_url=issue['issue_url'], source_run_id=source,
                       target='develop', train_pack_id=job['pack_id'])
        _launch(root, store, row, job, request)


def advance_train(root, fleet, watched):
    store = FleetStore(fleet.storage.database)
    job = store.automatic()
    rows = store.rows()
    if not job.get('active'):
        _claim(root, fleet, store, job, rows)
        return
    row = {r.train_id: r for r in rows}[job['train_id']]
    watched.update(job[k] for k in ('pack_run_id', 'promotion_run_id') if job.get(k))
    stage = job['stage']
    if stage == 'pack':
        _pack_result(root, fleet, store, row, job)
    elif stage in ('promotion', 'launch_promotion'):
        _promotion(root, fleet, store, row, job)
    elif stage == 'reserve':
        last = DispatchIndex(fleet.storage.database).last_dispatch('develop')
        if not last or last['pack_id'] != job['pack_id']:
            reserve_dispatch(root, fleet, fleet.read().revision, job['pack_id'])
        store.advance(job, row, dict(job, stage='launch_promotion'))
    elif stage == 'launch_pack':
        _launch(root, store, row, job, job['request'])
    elif stage == 'prepare':
        _prepare(root, fleet, store, row, job)
