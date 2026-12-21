"""Apply one human-confirmed red Pack decision, never a promotion or a replacement Run."""

from ..connectors.git.workspace import WorkspaceError  # noqa: TID252 - relocatable Hermes payload
from ..core.run_store import RunStore, writer_lock  # noqa: TID252 - relocatable Hermes payload
from ..storage.database import Database  # noqa: TID252 - relocatable Hermes payload
from ..storage.train_queue import QueueChanged, QueueStorage  # noqa: TID252 - relocatable Hermes payload
from . import disposition, trigger
from .graph import digest

__all__ = ['APPLY', 'apply']

APPLY = 'train_pack_apply_disposition'
_FIELDS = {'gate_call_id', 'probe_id', 'interaction_id', 'read_call_id'}
_LOCKED = dict(ready=False, dispatchable=False, ejection_authorized=False)


def _finished(snapshot, tool, call):
    control = snapshot['control']
    rows = [r for r in snapshot['decisions'] if r['kind'] == 'task_tool_finished' and r['call_id'] == call]
    if len(rows) != 1:
        raise WorkspaceError('missing_disposition_receipt')
    row = rows[0]
    if (row['tool_name'] != tool or row['status'] != 'ok' or row['task_name'] != trigger.TRIAGE
            or row.get('late_after_stop') or row.get('late_after_takeover')
            or row['claim_id'] != control['claims'][trigger.TRIAGE]['claim_id']
            or row['binding_id'] != control['binding']['binding_id']):
        raise WorkspaceError('invalid_disposition_receipt')
    return row['result']


def _confirmed(snapshot, args):
    read = _finished(snapshot, disposition.READ, args['read_call_id'])
    offer = _finished(snapshot, trigger.SUB_READ, read['disposition']['offer_call_id'])
    answer = disposition.readback(snapshot, offer, args['interaction_id'])
    scope = offer['disposition_offer']['failure_comparison']
    control = snapshot['control']
    if (answer['decision'] != 'isolate' or read != dict(**_LOCKED, disposition=answer)
            or scope['pack_run_id'] != snapshot['run_id'] or scope['stop_revision'] != control.get('stop_revision')
            or scope['binding_epoch'] != control['binding']['binding_epoch']
            or any(offer[k] != args[k] for k in ('probe_id', 'gate_call_id'))):
        raise WorkspaceError('isolation_not_confirmed')
    remaining = [c['source_run_id'] for c in scope['remaining_cars']]
    record = {k: scope[k] for k in ('pack_run_id', 'operation_id', 'base_sha', 'revision', 'queue_revision',
                                    'suspect', 'remaining_cars', 'claim_id', 'binding_id', 'binding_epoch',
                                    'stop_revision', 'gate_digest', 'selection_digest', 'assembly_digest')}
    record.update(args, **answer)
    record.update(target='develop', applied=True, attempt_status='superseded', remaining_source_run_ids=remaining,
                  committed_queue_revision=scope['queue_revision'] + 1, committed_revision=scope['revision'] + 1,
                  next_route='new_pack_run' if len(remaining) > 1 else 'native_single', requires_new_gate=True)
    return offer, record


def _saved(storage, receipt):
    saved = storage.read(identity='train-disposition:' + receipt['pack_run_id'])
    if saved is None:
        return False
    if not isinstance(saved, dict) or saved.get('receipt') != receipt:
        raise WorkspaceError('conflicting_disposition')
    return True


def _commit(root, snapshot, storage, facts, authorize):
    selected, assembly, receipt = facts
    owner = receipt['pack_run_id']
    store = RunStore(root)
    # Order locks as in Run publication. No network or Git work under either lock.
    with writer_lock(root / 'evolis' / 'runs' / owner / 'writer.lock'):
        live = store.read(owner)
        last = live['decisions'][-1]
        if (live['revision'] != snapshot['revision'] + 1 or last['kind'] != 'task_tool_started'
                or last.get('tool_name') != APPLY or last.get('claim_id') != receipt['claim_id']
                or last.get('binding_id') != receipt['binding_id']):
            raise WorkspaceError('stale_disposition_turn')
        try:
            storage.isolate(selected, assembly, receipt, authorize)
        except QueueChanged as exc:
            raise WorkspaceError('stale_disposition') from exc


def apply(root, snapshot, args, authorize, replay):
    if args.keys() != _FIELDS or not all(isinstance(v, str) and v for v in args.values()):
        raise WorkspaceError('invalid_disposition_request')
    authorize()
    offer, receipt = _confirmed(snapshot, args)
    storage = QueueStorage(Database.for_profile(root), 'develop')
    if not _saved(storage, receipt):
        current, selected = replay()
        checkpoint = storage.read(identity='train-assembly:' + snapshot['run_id'])
        if (current != offer or selected.get('tail') or digest(selected) != receipt['selection_digest']
                or not isinstance(checkpoint, dict) or digest(checkpoint['assembly']) != receipt['assembly_digest']):
            raise WorkspaceError('stale_disposition_inputs')
        _commit(root, snapshot, storage, (selected, checkpoint['assembly'], receipt), authorize)
        if not _saved(storage, receipt):
            raise WorkspaceError('missing_disposition_commit')
    authorize()
    return dict(**_LOCKED, disposition=receipt)
