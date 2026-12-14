"""A local green Pack manifest. Never an approval, dispatch reservation or promotion."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..connectors.git.workspace import WorkspaceError  # noqa: TID252 - relocatable Hermes payload
from ..storage.database import Database  # noqa: TID252 - relocatable Hermes payload
from ..storage.train_queue import QueueChanged, QueueStorage  # noqa: TID252 - relocatable Hermes payload
from ..workflows.merge_train.fleet import Fleet  # noqa: TID252 - relocatable Hermes payload
from . import assembly
from .graph import digest

__all__ = ['READ', 'TASK', 'WRITE', 'execute', 'resolve']

TASK = 'pack-handoff'
WRITE = 'train_pack_manifest_write'
READ = 'train_pack_readback'


def _sources(storage, selected):
    queue = Fleet(storage).read()
    ids = selected['ordered_source_run_ids']
    if (queue.revision != selected['queue_revision'] or queue.state.paused
            or list(queue.plan.ready[:len(ids)]) != ids):
        raise WorkspaceError('stale_handoff_queue')
    nodes = {n.run_id: n for n in queue.state.nodes}
    result = []
    for key, car in zip(ids, selected['cars'], strict=True):
        pin = nodes[key].pinned_car()
        if (key, pin.head, pin.fixed_tag) != (car['source_run_id'], car['head_sha'], car['fixed_tag']):
            raise WorkspaceError('stale_handoff_source')
        result.append(dict(run_id=key, branch=pin.branch, head_sha=pin.head, tag=pin.fixed_tag))
    return result


def resolve(root, snapshot, call, authorize=None, *, completed_claim=None):
    selected, record, proof, report = assembly.green_inputs(root, snapshot, call)
    storage = QueueStorage(Database.for_profile(root), 'develop')
    if completed_claim and authorize is not None:
        raise WorkspaceError('closed_pack_claim')
    owner = completed_claim or snapshot['control']['claims'][TASK]['claim_id']
    scope = {k: selected[k] for k in ('repository', 'target', 'queue_revision', 'operation_id', 'pack_run_id',
                                       'binding_id', 'stop_revision', 'definition_digest', 'workflow_digest')}
    candidate = {k: record[k] for k in ('base_sha', 'head_sha', 'tree_sha', 'version', 'merges', 'changelog_digest')}
    body = dict(**scope, **candidate, schema='evolis.train-pack/v1', handoff_claim_id=owner,
                sources=_sources(storage, selected), ejected=[], ejection_reasons={}, selection_digest=digest(selected),
                assembly_digest=digest(record), gate=proof, triage_call_id=call, triage_digest=digest(report))
    checksum = digest(body)
    manifest = dict(body, pack_id=checksum[:32], manifest_digest=checksum)
    try:
        storage.handoff(selected, record, manifest, authorize)
    except QueueChanged as exc:
        raise WorkspaceError('unverified_handoff') from exc
    return dict(pack_id=manifest['pack_id'], manifest_digest=checksum, triage_call_id=call, dispatchable=False,
                pack_run_id=selected['pack_run_id'], handoff_claim_id=owner, head_sha=record['head_sha'])


def execute(root: Path, snapshot: dict[str, Any], _cwd: Path | None, tool: str,
            args: dict[str, Any], authorize: Callable[[], None]) -> dict[str, Any]:
    if tool not in (WRITE, READ) or _cwd is not None or args.keys() != {'triage_call_id'}:
        raise WorkspaceError('invalid_handoff_request')
    authorize()
    receipt = resolve(root, snapshot, args['triage_call_id'], authorize if tool == WRITE else None)
    authorize()
    return {'ready': tool == READ, 'handoff': receipt}
