"""Read-only eligibility of material for a continuation, never a Checkout decision."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .checkout import BUILTIN_ACCEPTANCE
from .checkout_evidence import file_digests, validate
from .workflow_registry import ContextVerifier

__all__ = ['CheckoutMaterial', 'Planner', 'Row']

Row = dict[str, Any]
Planner = Callable[..., tuple[Row | None, Row | None]]


def _current(row: Row, scope: Row, fence: int | None) -> bool:
    # Ordinary tool and Evidence rows may omit stop_revision. Their journal
    # position is still fenced by the last Stop, even for an unchanged claim.
    return (not row.get('late_after_stop') and not row.get('late_after_takeover')
            and row.get('stop_revision', fence) == fence
            and all(row.get(key) == value for key, value in scope.items()))


def _latest_call(rows: list[Row], record: Row, tools: list[str]) -> bool:
    call = record['metadata']['call_id']
    if not call:
        return False
    # A later readback, error or new dispatch for this tool supersedes the
    # selected candidate. An unrelated tool cannot certify it or revoke it.
    finished = [row for row in rows if row['kind'] == 'task_tool_finished' and row.get('call_id') == call]
    if len(finished) != 1:
        return False
    receipt = finished[0]
    tool = receipt.get('tool_name')
    if tool not in tools or receipt.get('status') != 'ok' or receipt.get('result', {}).get('ready') is False:
        return False
    last = next(row for row in reversed(rows) if row['kind'] in ('task_tool_started', 'task_tool_finished')
                and row.get('tool_name') == tool)
    return last is receipt and rows.index(receipt) < rows.index(record)


def _verified(snapshot: Row, task: Row, scope: Row, record: Row, root: Path | None) -> bool:
    rules: dict[str, Row] = dict(task.get('checkout', ()))
    rule = rules.get('success', {})
    metadata, refs = record['metadata'], record['evidence']
    if root is None and any(item['kind'] == 'file' for item in refs.values()):
        return False  # A detached observer has no authority to resolve file paths.
    folder = root.resolve() / 'evolis' / 'evidence' / snapshot['run_id'] if root else Path()
    missing, _, values = validate(rule, metadata, refs, folder)
    if missing:
        return False
    digests = file_digests(values, missing)
    if missing or digests != record.get('evidence_file_digests', {}):
        return False
    methods: list[str] = list(dict.fromkeys([*task['acceptance'], *rule.get('methods', ())]))
    for name in methods:
        # Never run remote probes or unregistered callbacks while planning.
        if name.startswith('evolis.experiment_'):
            return False
        verifier = BUILTIN_ACCEPTANCE[name]
        args = (snapshot, scope['task_name'], scope['claim_id']) if isinstance(verifier, ContextVerifier) else ()
        if verifier(*args, metadata.copy(), values.copy()) not in ([], ()):
            return False
    return True


@dataclass(frozen=True)
class CheckoutMaterial:
    snapshot: Row
    profile_root: Path | None

    def check(self, node: Row, record: Row) -> bool:
        """Check the newest proposal only; never resurrect a superseded success."""
        try:
            return self._eligible(node, record)
        except Exception:
            # Like Checkout, a verifier failure cannot authorize success.
            return False

    def _eligible(self, node: Row, record: Row) -> bool:
        task_id, task = node['id'], node['task']
        control = self.snapshot['control']
        scope = dict(task_name=task_id, binding_id=control['binding']['binding_id'],
                     claim_id=control['claims'][task_id]['claim_id'])
        fence = control.get('stop_revision')
        decisions: list[Row] = self.snapshot['decisions']
        last = next((row for row in reversed(decisions) if row['kind'] in ('checkout', 'checkout_evidence')
                     and _current(row, scope, fence)), None)
        if last is not record or record.get('error'):
            return False
        rows = [row for row in decisions[fence or 0:] if _current(row, scope, fence)]
        if not rows or not any(row is record for row in rows):
            return False
        if 'call_id' in record['metadata'] and not _latest_call(rows, record, task['tools']):
            return False
        # The PDF review success gate needs live provider state, not just a receipt.
        if self.snapshot['definition']['id'] == 'math-paper' and task_id == 'review':
            return False
        return _verified(self.snapshot, task, scope, record, self.profile_root)
