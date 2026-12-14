"""Read the native conflict path without triggering Actions or issuing a CI verdict."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..connectors.git.workspace import WorkspaceError  # noqa: TID252 - relocatable Hermes payload
from . import assembly
from .graph import digest

__all__ = ['TASK', 'TOOL', 'execute', 'local_history', 'verify']

TASK = 'pack-gate'
TOOL = 'train_pack_gate_read'


def local_history(decisions):
    """Unknown tools and any external intent invalidate the no-trigger proof."""
    tools = {assembly.intake.TASK: assembly.intake.TOOL, assembly.TASK: assembly.TOOL, TASK: TOOL}
    for row in decisions:
        if row['kind'] in {'await_operation', 'external_operation_started', 'external_operation_finished',
                           'delivery_write_intent'}:
            return False
        if row['kind'] in {'task_tool_started', 'task_tool_finished'} and (
                row.get('task_name') not in tools or tools[row['task_name']] != row.get('tool_name')):
            return False
    return True


def _read(root, snapshot, call):
    if not local_history(snapshot['decisions']):
        raise WorkspaceError('unverified_gate_history')
    record = assembly.accepted_assembly(root, snapshot, call)
    if record['status'] != 'conflict_for_triage':
        raise WorkspaceError('actions_receipt_required')
    return dict(status='not_triggered_conflict', triggered=False, dispatchable=False,
                pack_run_id=snapshot['run_id'], operation_id=record['operation_id'], base_sha=record['base_sha'],
                assembly_call_id=call, assembly_digest=digest(record), conflict_digest=record['conflict_digest'],
                gate_claim_id=snapshot['control']['claims'][TASK]['claim_id'])


def execute(root: Path, snapshot: dict[str, Any], _cwd: Path | None, tool: str,
            args: dict[str, Any], authorize: Callable[[], None]) -> dict[str, Any]:
    if tool != TOOL or _cwd is not None or args.keys() != {'assembly_call_id'}:
        raise WorkspaceError('invalid_gate_request')
    authorize()
    proof = _read(root, snapshot, args['assembly_call_id'])
    authorize()
    return {'ready': True, 'gate': proof}


def verify(root: Path, snapshot: dict[str, Any], proof: dict[str, Any]) -> list[str]:
    expected = _read(root, snapshot, proof['assembly_call_id'])
    return [] if digest(proof) == digest(expected) else ['gate_receipt_changed']
