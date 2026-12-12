"""Durable delegation admission and receipt reconciliation for a claimed Task."""

import logging
import re
from contextvars import copy_context
from dataclasses import dataclass
from hashlib import sha256
from threading import Thread
from time import time
from typing import Any
from uuid import uuid4

from ...core import run_store, session_binding
from ...ports import delegation
from ...workflows.development.builtin_pipeline import native_review_brief  # noqa: TID252 - relocatable Hermes payload
from .review_reader import ReviewReader

__all__ = ['TOOL', 'AwaitTool', 'HostSubagentDelegation']

TOOL = 'evolis_await_tool'
TERMINAL = frozenset({'SUCCEEDED', 'FAILED', 'INTERRUPTED', 'CANCELLED'})
MAX_GOAL_LENGTH = 4096
logger = logging.getLogger(__name__)


def _handle(value):
    return value if isinstance(value, dict) else value.to_dict()


def _record(value, name, default=None):
    return value.get(name, default) if isinstance(value, dict) else getattr(value, name, default)


def _terminal_receipt(result, handle):
    state = _record(result, 'terminal_state')
    digest = _record(result, 'result_hash')
    if (state not in TERMINAL or not isinstance(digest, str) or not re.fullmatch(r'[a-f0-9]{64}', digest)
            or _handle(_record(result, 'handle')) != handle):
        return None
    summary = _record(result, 'summary')
    return {'child_state': str(getattr(state, 'value', state)), 'result_hash': digest,
            **({'summary': summary[:32768]} if isinstance(summary, str) else {})}


def _operation(snapshot, operation_id):
    return next((row for row in reversed(snapshot['decisions']) if row.get('kind') == 'await_operation'
                 and row['operation_id'] == operation_id), None)


def _receipt(snapshot, operation):
    return {'run_id': snapshot['run_id'], 'task_name': operation['task_name'],
            'operation_id': operation['operation_id'], 'status': operation['status'],
            'task_state': snapshot['task_states'][operation['task_name']],
            **{key: operation[key] for key in ('child_state', 'summary', 'result_hash') if key in operation}}


@dataclass(frozen=True)
class _Scope:
    caller: session_binding.Caller
    task_name: str
    turn_id: str | None
    binding_id: str | None = None


def _check_identity(operation, task_name, binding_id, goal_hash):
    if (operation['task_name'], operation['binding_id']) != (task_name, binding_id) or (
            goal_hash is not None and operation['goal_hash'] != goal_hash):
        raise session_binding.ControlDenied('operation_id belongs to a different delegation.')


class AwaitTool:
    def __init__(self, binding, lifecycle, *, wake_available=lambda: False, review_host=None):
        self.binding = binding
        self.store = binding.store
        self.lifecycle = lifecycle
        self.wake_available = wake_available
        self.reader = (ReviewReader(self.store, self._authorized, binding.profile_root, review_host)
                       if review_host is not None else None)

    def call(self, caller: session_binding.Caller, task_name: str, operation_id: str,
             goal: str | None = None, *, turn_id: str | None = None) -> dict[str, Any]:
        return self._operate(_Scope(caller, task_name, turn_id), operation_id, goal)

    def delegation_port(self, caller: session_binding.Caller, task_name: str, *,
                        turn_id: str | None = None) -> delegation.DelegationPort:
        """Bind the host port to the same Task and controller as the legacy tool."""
        return HostSubagentDelegation(self, caller, task_name, turn_id=turn_id)

    def _admit(self, scope, operation_id, goal):
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', operation_id):
            raise ValueError('operation_id must be 1–64 ASCII letters, digits, underscores or hyphens.')
        if goal is not None and (not goal.strip() or len(goal) > MAX_GOAL_LENGTH):
            raise ValueError('Delegation goal must be nonempty and at most 4096 characters.')
        snapshot = self.binding.bound_run(scope.caller)
        control = session_binding.require_controller(snapshot, scope.caller)
        binding_id = control['binding']['binding_id']
        if scope.binding_id is not None and scope.binding_id != binding_id:
            raise session_binding.ControlDenied('The delegation port belongs to a different Run binding.')
        if control.get('execution_allowed') is not True:
            raise session_binding.ControlDenied('Run execution is not permitted.')
        session_binding.require_current_turn(self.store, snapshot, scope.turn_id)
        operation = _operation(snapshot, operation_id)
        goal_hash = sha256(goal.encode()).hexdigest() if goal is not None else None
        if operation is not None:
            _check_identity(operation, scope.task_name, binding_id, goal_hash)
        else:
            if goal is None:
                raise ValueError('Unknown operation_id; supply a goal only for a new delegation.')
            self._require_new_operation(snapshot, scope)
        return snapshot, operation, goal_hash

    @staticmethod
    def _require_new_operation(snapshot, scope):
        task_name = scope.task_name
        claim = (snapshot['control']['claims'].get(task_name) or {}).get('claim_id')
        if not claim:
            raise session_binding.ControlDenied('An effective Task claim is required.')
        session_binding.require_execution(snapshot, scope.caller, task_id=task_name, claim_id=claim)
        current = next((node for node in snapshot['definition']['tasks']
                        if snapshot['task_states'][node['id']] not in ('C', 'S')), None)
        if current is None or current['id'] != task_name or TOOL not in current['task']['tools']:
            raise session_binding.ControlDenied('The current Task does not authorize delegation.')

    def _operate(self, scope, operation_id, goal, *, submit_only=False):
        snapshot, operation, goal_hash = self._admit(scope, operation_id, goal)
        if operation is not None and (submit_only or operation['status'] == 'finished'):
            return _receipt(snapshot, operation)  # Read only, even after Task advancement.
        if operation is not None and not self._matches(snapshot, operation):
            raise session_binding.ControlDenied('The operation is not the current wait for this Task claim.')
        if self.lifecycle is None:
            raise session_binding.ControlDenied('This Hermes host does not expose the subagent lifecycle API.')
        stop_revision = snapshot['control'].get('stop_revision')
        if operation is None:
            brief = native_review_brief(self.binding.profile_root, snapshot, scope.task_name)
            try:
                operation = self._reserve(snapshot, scope, operation_id, goal_hash, brief)
            except run_store.RunConflictError:
                if not submit_only:
                    raise
                latest = self.store.read(snapshot['run_id'])
                existing = _operation(latest, operation_id)
                if existing is None:
                    raise
                _check_identity(existing, scope.task_name, snapshot['control']['binding']['binding_id'], goal_hash)
                return _receipt(latest, existing)
            return self._launch(operation, scope.caller, (goal, brief), stop_revision, submit_only=submit_only)
        handle = (snapshot['control'].get('await') or {}).get('handle')
        if handle is None:
            # 'launching' alone cannot prove a process still owns the launch.
            return _receipt(snapshot, {**operation, 'status': 'unknown'})
        receipt = self._poll(operation, handle, stop_revision)
        return receipt if receipt is not None else self._update(operation, 'waiting', stop_revision)

    def _reserve(self, snapshot, scope, operation_id, goal_hash, brief):
        control = snapshot['control']
        task_name = scope.task_name
        operation = dict(kind='await_operation', operation_id=operation_id, run_id=snapshot['run_id'],
                         task_name=task_name, binding_id=control['binding']['binding_id'],
                         claim_id=control['claims'][task_name]['claim_id'], correlation_id=uuid4().hex,
                         goal_hash=goal_hash, status='launching', started_at=time())
        if scope.caller.session_key and scope.turn_id and self.wake_available():
            operation.update(session_id=scope.caller.session_id, origin_turn_id=scope.turn_id,
                             stop_revision=control.get('stop_revision'))
        reader = self.reader if brief is not None else None
        # Capacity denial must not commit a Q wait without a child.
        if brief is not None:
            if reader is None:
                raise ValueError('The Hermes review material reader is unavailable.')
            operation['review_materials'] = brief.pin  # Only pin + digest; never the candidate bytes.
            reader.reserve(brief, operation, control.get('stop_revision'), parent_id=scope.caller.session_id)
        # Q is the exclusive reservation. No lock spans the host side effect, and a CAS loser never launches.
        control['await'] = {'operation_id': operation_id}
        try:
            self.store.commit(snapshot['run_id'], expected_revision=snapshot['revision'], task_states={task_name: 'Q'},
                              control=control, decision=operation)
        except BaseException:
            if reader is not None:
                reader.discard(operation)
            raise
        return operation

    def _launch(self, operation, caller, request, stop_revision, *, submit_only):
        goal, brief = request
        confirmed = self.store.read(operation['run_id'])
        if not self._authorized(confirmed, operation, stop_revision):
            if brief is not None and self.reader is not None:
                self.reader.discard(operation)
            return self._update(operation, 'unknown', stop_revision)
        try:
            handle = self._launch_handle(operation, caller, brief.goal if brief else goal)
            if brief is not None and self.reader is not None:
                self.reader.attach(operation, handle)
        except Exception:
            # A lost response may mean the child started. Never replay launch, including after restart.
            if brief is not None and self.reader is not None:
                self.reader.discard(operation)
            return self._update(operation, 'unknown', stop_revision)
        receipt = self._update(operation, 'waiting', stop_revision, handle=handle)
        if receipt['status'] == 'waiting' and not submit_only:
            terminal = self._poll(operation, handle, stop_revision)
            if terminal is not None:
                return terminal
            receipt = self._update(operation, 'waiting', stop_revision)
        if receipt['status'] in ('waiting', 'late'):
            self._watch_terminal(operation, handle, stop_revision)
        return receipt

    def _launch_handle(self, operation, caller, goal):
        handle = _handle(self.lifecycle.launch({
            'goal': goal, 'role': 'leaf', 'allowed_toolsets': ['evolis'],
            'parent_session_id': caller.session_id, 'correlation_id': operation['correlation_id'],
            'metadata': {key: operation[key] for key in ('run_id', 'task_name', 'operation_id')},
        }))
        if (handle.get('parent_session_id') != caller.session_id
                or handle.get('correlation_id') != operation['correlation_id']
                or not handle.get('subagent_id') or not handle.get('capability')):
            raise ValueError('Host handle does not match the operation.')
        return handle

    def _poll(self, operation, handle, stop_revision):
        try:
            result = self.lifecycle.result(handle)
            if _record(result, 'terminal_state') != 'UNKNOWN' and _record(result, 'ready') is not True:
                waited = self.lifecycle.wait(handle, timeout_seconds=1)
                if _record(waited, 'timed_out') is True:
                    return None
                result = self.lifecycle.result(handle)
            state = _record(result, 'terminal_state')
            if state == 'UNKNOWN':
                return self._update(operation, 'unknown', stop_revision)
            if _record(result, 'ready') is not True:
                return None
            receipt = _terminal_receipt(result, handle)
            if receipt is None:
                return self._update(operation, 'mismatched', stop_revision)
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
            return self._update(operation, 'unknown', stop_revision)
        return self._update(operation, 'finished', stop_revision, receipt=receipt)

    def _watch_terminal(self, operation, handle, stop_revision):
        # Only the launch path starts a watcher. The native wait blocks on the
        # child, not on a polling loop. Keep the original parent context because
        # Hermes scopes lifecycle reads to that parent; never transfer the handle.
        def observe():
            try:
                waited = self.lifecycle.wait(handle, timeout_seconds=None)
                if _record(waited, 'completed') is not True:
                    return
                result = self.lifecycle.result(handle)
                if _record(result, 'ready') is True and (receipt := _terminal_receipt(result, handle)):
                    self._update(operation, 'finished', stop_revision, receipt=receipt, audit_only=True)
            except Exception as exc:
                # Avoid logging the capability, result text or host exception payload.
                logger.warning('Await terminal observation failed (%s)', type(exc).__name__)

        context = copy_context()
        Thread(target=context.run, args=(observe,), daemon=True, name='evolis-await-terminal').start()

    @staticmethod
    def _matches(snapshot, operation):
        control = snapshot['control']
        task = operation['task_name']
        claim = control['claims'].get(task) or {}
        return (snapshot['task_states'][task] == 'Q'
                and (control.get('await') or {}).get('operation_id') == operation['operation_id']
                and (control.get('binding') or {}).get('binding_id') == operation['binding_id']
                and claim.get('binding_id') == operation['binding_id']
                and claim.get('claim_id') == operation['claim_id'])

    @classmethod
    def _authorized(cls, snapshot, operation, stop_revision):
        control = snapshot['control']
        return (snapshot['run_id'] == operation['run_id'] and cls._matches(snapshot, operation)
                and control.get('execution_allowed') is True
                and control.get('stop_revision') == stop_revision)

    def _material_result(self, existing, operation):
        if 'review_materials' not in existing:
            return {}
        return {'review_materials_complete': bool(self.reader and self.reader.complete(operation)),
                'review_materials_verified': bool(self.reader and self.reader.verified(operation))}

    def _release_materials(self, operation, status):
        if status == 'finished' and self.reader:
            self.reader.discard(operation)

    def _update(self, operation, status, stop_revision, *, handle=None, receipt=None, audit_only=False):
        for _ in range(8):
            snapshot = self.store.read(operation['run_id'])
            existing = _operation(snapshot, operation['operation_id'])
            if existing is None:
                raise session_binding.ControlDenied('The persisted delegation operation is unavailable.')
            control, changes = snapshot['control'], {}
            current = self._matches(snapshot, operation)
            authorized = self._authorized(snapshot, operation, stop_revision)
            # Preserve the host handle even when stopped; a future explicit poll
            # can reconcile it. Results of revoked polls cannot clear Q.
            if existing['status'] == 'finished':
                return _receipt(snapshot, existing)
            auto = bool(audit_only and authorized and existing.get('origin_turn_id') and self.wake_available())
            if audit_only and authorized and not auto:
                return _receipt(snapshot, existing)  # Unsupported hosts keep explicit same-ID polling.
            if not current or (status == 'finished' and not authorized):
                event = {**existing, 'kind': 'await_late', 'status': status, **(receipt or {})}
                if any(all(row.get(key) == event.get(key) for key in (
                        'kind', 'operation_id', 'correlation_id', 'status', 'result_hash', 'child_state'))
                       for row in snapshot['decisions']):
                    return {**_receipt(snapshot, existing), 'status': 'late'}
                update = existing
            else:
                update = dict(existing, status=status)
                if receipt is not None:
                    update.update(receipt)
                event = update
                if handle is not None:
                    control['await']['handle'] = handle  # Never put the capability in public receipts.
                if status == 'finished':
                    update.update(self._material_result(existing, operation))
                    changes[operation['task_name']] = 'R'
                    del control['await']
                    if auto:
                        update['delivery_id'] = uuid4().hex
                elif handle is None and update == existing:
                    return _receipt(snapshot, existing)
            try:
                snapshot = self.store.commit(snapshot['run_id'], expected_revision=snapshot['revision'],
                                             task_states=changes, control=control, decision=event)
                self._release_materials(operation, status)
                return {**_receipt(snapshot, update), **({'status': 'late'} if event is not update else {})}
            except run_store.RunConflictError:
                continue
        raise run_store.RunConflictError(
            'Delegation status could not be saved; poll the same operation_id, do not relaunch.')


class HostSubagentDelegation:
    """DelegationPort backed by the Hermes lifecycle and the durable Run ledger."""

    def __init__(self, tool: AwaitTool, caller: session_binding.Caller, task_name: str, *, turn_id: str | None = None):
        self._tool = tool
        binding = tool.binding.bound_run(caller)['control']['binding']
        self._scope = _Scope(caller, task_name, turn_id, binding['binding_id'])

    def delegate(self, operation_id: str, target: delegation.DelegationTarget, goal: str) -> None:
        if target != 'host_subagent':
            raise ValueError('This delegation port only supports host_subagent.')
        self._tool._operate(self._scope, operation_id, goal, submit_only=True)

    def await_operation(self, operation_id: str) -> delegation.DelegationResult:
        receipt = self._tool._operate(self._scope, operation_id, None)
        if receipt['status'] != 'finished':
            # The frozen port has no unknown result: only a verified terminal receipt can leave pending.
            return delegation.DelegationResult('pending')
        state = 'succeeded' if receipt['child_state'] == 'SUCCEEDED' else 'failed'
        return delegation.DelegationResult(state, receipt.get('summary'))
