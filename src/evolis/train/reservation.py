"""Verify a native Pack Run and its durable readback before explicit local reservation."""

from dataclasses import asdict

from ..core.run_store import RunStore  # noqa: TID252 - relocatable Hermes payload
from ..core.session_binding import terminal_state  # noqa: TID252 - relocatable Hermes payload
from ..core.workflow import read_workflow_definition  # noqa: TID252 - relocatable Hermes payload
from ..storage.train_queue import QueueChanged  # noqa: TID252 - relocatable Hermes payload
from . import assembly, handoff
from .graph import digest

__all__ = ['check', 'unchanged', 'verify']
_MIN_CARS = 2


def _completed(root, manifest):
    run = RunStore(root).read(manifest['pack_run_id'])
    flow = assembly.intake.WORKFLOW
    stages = (assembly.intake.TASK, assembly.TASK, assembly.gate.TASK, assembly.gate.TRIAGE, handoff.TASK)
    # RunStore preserves the v1 non-Git wire shape by omitting workspace, not writing null.
    definition = asdict(read_workflow_definition(root, flow))
    if (definition.pop('workspace') is not None or terminal_state(run) != 'completed'
            or run['task_states'] != dict.fromkeys(stages, 'S')
            or run['definition']['id'] != flow or run['control'].get('claims')
            or run['control'].get('stop_revision') != manifest['stop_revision']
            or run['control']['binding']['binding_id'] != manifest['binding_id']
            or digest(run['definition']) != manifest['definition_digest']
            or digest(definition) != manifest['definition_digest']):
        raise QueueChanged('native_pack_required')
    accepted, receipt = assembly.accepted_handoff(run)
    if (accepted['claim_id'] != manifest['handoff_claim_id'] or receipt['pack_id'] != manifest['pack_id']
            or receipt['manifest_digest'] != manifest['manifest_digest'] or receipt['dispatchable'] is not False):
        raise QueueChanged('native_pack_required')
    stamp = dict(run_id=run['run_id'], run_digest=digest(run), revision=run['revision'],
                 handoff_claim_id=accepted['claim_id'], readback_call_id=accepted['metadata']['call_id'])
    return run, receipt, stamp


def _identity(manifest):
    body = {k: v for k, v in manifest.items() if k not in {'manifest_digest', 'pack_id', 'run_id', 'revision'}}
    checksum = digest(body)
    if (manifest.get('schema') != 'evolis.train-pack/v1' or manifest['pack_id'] != checksum[:32]
            or manifest['manifest_digest'] != checksum or manifest['run_id'] != 'train-pack:' + manifest['pack_id']
            or manifest['revision'] != 0 or manifest['target'] != 'develop' or manifest['ejected']
            or manifest['ejection_reasons'] or len(manifest['sources']) < _MIN_CARS):
        raise QueueChanged('native_pack_required')


def verify(root, manifest):
    """Revalidate before the dispatch epoch changes. A closed claim can never write a manifest."""
    _identity(manifest)
    run, receipt, stamp = _completed(root, manifest)
    live = handoff.resolve(root, run, manifest['triage_call_id'], completed_claim=stamp['handoff_claim_id'])
    if digest(live) != digest(receipt):
        raise QueueChanged('native_pack_required')
    return stamp


def unchanged(root, manifest, stamp):
    """Local file reads only inside the reservation transaction. Never rerun provider I/O there."""
    try:
        return _completed(root, manifest)[2] == stamp
    except (KeyError, AttributeError, OSError, TypeError, RuntimeError, ValueError, StopIteration):
        return False


def check(root, index, active):
    """After reservation, compare the exact pre-reservation evidence, not a new queue selection."""
    manifest = index.pack(active['pack_id'])
    _identity(manifest)
    _, _, stamp = _completed(root, manifest)
    expected = dict(manifest, run_id='train-dispatch:develop', revision=active['revision'],
                    phase='pending_promotion', pack_checkout=stamp)
    if active.get('promotion_run_id'):
        expected['promotion_run_id'] = active['promotion_run_id']
    if digest(expected) != digest(active):
        raise QueueChanged('native_pack_required')
    return stamp
