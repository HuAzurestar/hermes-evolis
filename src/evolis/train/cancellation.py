"""Release only a proven idle, local-only cancelled tail. Never recycle its Git tree."""

import sqlite3
from pathlib import Path

from ..core import run_cancel  # noqa: TID252 - relocatable Hermes payload
from ..core.run_store import RunStore  # noqa: TID252 - relocatable Hermes payload
from ..storage.database import Database  # noqa: TID252 - relocatable Hermes payload
from ..storage.train_queue import QueueStorage  # noqa: TID252 - relocatable Hermes payload
from . import assembly
from .graph import digest

__all__ = ['cancel_run', 'cancelled_owner', 'reconcile']

_UNVERIFIED = (OSError, ValueError, RuntimeError, TypeError, KeyError, IndexError, sqlite3.Error)


def _local_only(run, selected, saved):
    intake = assembly.intake
    tools = {intake.TASK: intake.TOOL, assembly.TASK: assembly.TOOL}
    if (run['definition']['id'] != intake.WORKFLOW or run.get('workspace')
            or selected['definition_digest'] != digest(run['definition'])
            or (run.get('execution_scope') or {}).get('review_only')
            or any(state != 'C' and name not in tools for name, state in run['task_states'].items())):
        return False
    seen = False
    for row in run['decisions']:
        if row['kind'] in {'await_operation', 'external_operation_started', 'delivery_write_intent'}:
            return False
        if row['kind'] not in {'task_tool_started', 'task_tool_finished'}:
            continue
        if tools.get(row['task_name']) != row['tool_name']:
            return False
        if row['kind'] != 'task_tool_finished' or row.get('status') != 'ok':
            continue
        if (row['tool_name'] == intake.TOOL and row['binding_id'] == selected['binding_id']
                and row['claim_id'] == selected['claim_id'] and row['result'].get('selection') == selected):
            seen = True
        if saved and row['tool_name'] == assembly.TOOL and row['result'].get('assembly') != saved['assembly']:
            return False
    return seen


def cancelled_owner(root, selected):
    """Cheap refusal before a competing preview can cause any live source checks."""
    try:
        run = RunStore(root).read(selected['pack_run_id'])
        return run_cancel.quiescent_cancellation(run['control'], run['decisions']) is not None
    except _UNVERIFIED:
        return False


def _verify(root, selected, saved):
    run = RunStore(root).read(selected['pack_run_id'])
    revision = run_cancel.quiescent_cancellation(run['control'], run['decisions'])
    if not revision or not _local_only(run, selected, saved):
        return None
    starts = [row for row in run['decisions'] if row['kind'] == 'task_tool_started'
              and row['tool_name'] == assembly.TOOL]
    if saved and not any(row['claim_id'] == saved['assembly']['assembly_claim_id']
                         and row['binding_id'] == selected['binding_id'] for row in starts):
        return None
    if not assembly.retirable_tree(root, selected, saved, starts):
        return None
    return revision


def _tree_stamp(root, owner):
    """Recheck the path and Git link cheaply at CAS, including absence before assembly."""
    path = root.resolve(strict=True) / 'evolis' / 'train' / 'assembly' / owner
    if path.resolve() != path:
        raise ValueError('unsafe_assembly_path')
    try:
        directory = path.lstat()
    except FileNotFoundError:
        return None
    link = (path / '.git').lstat()
    return tuple((s.st_dev, s.st_ino, s.st_ctime_ns) for s in (directory, link))


def reconcile(root, storage, view, owner):
    """Only a cancellation or an authorized new intake may request this bounded CAS."""
    try:
        selected = view.get('tail_selection')
        if not selected or selected['pack_run_id'] != owner:
            return False
        saved = storage.read(identity='train-assembly:' + owner)
        stamp = _tree_stamp(root, owner)
        # Do not hold the Profile writer lock across filesystem or Git probes.
        revision = _verify(root, selected, saved)
        if revision is None:
            return False
        return storage.retire_cancelled_tail(view, saved, revision, lambda: _tree_stamp(root, owner) == stamp)
    except _UNVERIFIED:
        return False


def cancel_run(profile_root, run_id, **kwargs):
    result = run_cancel.cancel_run(profile_root, run_id, **kwargs)
    if not result['changed']:
        return result
    try:
        root = Path(profile_root).resolve(strict=True)
        if RunStore(root).read(run_id)['definition']['id'] == assembly.intake.WORKFLOW:
            storage = QueueStorage(Database.for_profile(root), 'develop')
            reconcile(root, storage, storage.snapshot(require_schema=True), run_id)
    except _UNVERIFIED:
        # Cancellation is permanent. A fresh intake can retry verified retirement.
        return result
    return result
