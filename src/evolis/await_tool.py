"""Durable delegation admission and receipt reconciliation for a claimed Task."""

from hashlib import sha256
import json
import re
from uuid import uuid4

from .run_store import RunConflictError
from .session_binding import ControlDenied, require_controller, require_current_turn, require_execution

TOOL = 'evolis_await_tool'
TERMINAL = frozenset({'SUCCEEDED', 'FAILED', 'INTERRUPTED', 'CANCELLED'})


def _handle(value):
    return value if isinstance(value, dict) else value.to_dict()


def _record(value, name, default=None):
    return value.get(name, default) if isinstance(value, dict) else getattr(value, name, default)


def _operation(snapshot, operation_id):
    return next((row for row in reversed(snapshot['decisions']) if row.get('kind') == 'await_operation'
                 and row['operation_id'] == operation_id), None)


def _receipt(snapshot, operation):
    return {'run_id': snapshot['run_id'], 'task_name': operation['task_name'],
            'operation_id': operation['operation_id'], 'status': operation['status'],
            'task_state': snapshot['task_states'][operation['task_name']],
            **{key: operation[key] for key in ('child_state', 'summary', 'result_hash') if key in operation}}


class AwaitTool:
    def __init__(self, binding, lifecycle):
        self.binding = binding
        self.store = binding.store
        self.lifecycle = lifecycle

    def call(self, caller, task_name, operation_id, goal=None, *, turn_id=None):
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', operation_id):
            raise ValueError('operation_id must be 1–64 ASCII letters, digits, underscores or hyphens.')
        if goal is not None and (not goal.strip() or len(goal) > 4096):
            raise ValueError('Delegation goal must be nonempty and at most 4096 characters.')
        snapshot = self.binding.bound_run(caller)
        control = require_controller(snapshot, caller)
        if control.get('execution_allowed') is not True:
            raise ControlDenied('Run execution is not permitted.')
        require_current_turn(self.store, snapshot, turn_id)
        claim = (control['claims'].get(task_name) or {}).get('claim_id')
        binding_id = control['binding']['binding_id']
        run_id = snapshot['run_id']
        operation = _operation(snapshot, operation_id)
        goal_hash = sha256(goal.encode()).hexdigest() if goal is not None else None
        if operation is not None:
            if (operation['task_name'], operation['binding_id']) != (task_name, binding_id) or (
                    goal_hash is not None and operation['goal_hash'] != goal_hash):
                raise ControlDenied('operation_id belongs to a different delegation.')
            if operation['status'] == 'finished':
                return _receipt(snapshot, operation)  # Read only, even after Task advancement.
            if not self._matches(snapshot, operation):
                raise ControlDenied('The operation is not the current wait for this Task claim.')
        else:
            if goal is None:
                raise ValueError('Unknown operation_id; supply a goal only for a new delegation.')
            if not claim:
                raise ControlDenied('An effective Task claim is required.')
            require_execution(snapshot, caller, task_id=task_name, claim_id=claim)
            current = next((node for node in snapshot['definition']['tasks']
                            if snapshot['task_states'][node['id']] not in ('C', 'S')), None)
            if current is None or current['id'] != task_name or TOOL not in current['task']['tools']:
                raise ControlDenied('The current Task does not authorize delegation.')
        if self.lifecycle is None:
            raise ControlDenied('This Hermes host does not expose the subagent lifecycle API.')
        stop_revision = control.get('stop_revision')
        if operation is None:
            operation = dict(kind='await_operation', operation_id=operation_id, run_id=run_id,
                             task_name=task_name, binding_id=binding_id, claim_id=claim,
                             correlation_id=uuid4().hex, goal_hash=goal_hash, status='launching')
            # Q is the exclusive reservation, before any host side effect. No write
            # lock is held across host calls, and a CAS loser never launches.
            control['await'] = {'operation_id': operation_id}
            self.store.commit(run_id, expected_revision=snapshot['revision'], task_states={task_name: 'Q'},
                              control=control, decision=operation)
            confirmed = self.store.read(run_id)
            if not self._authorized(confirmed, operation, stop_revision):
                return self._update(operation, 'unknown', stop_revision)
            try:
                handle = _handle(self.lifecycle.launch({
                    'goal': goal, 'role': 'leaf', 'allowed_toolsets': ['evolis'],
                    'parent_session_id': caller.session_id, 'correlation_id': operation['correlation_id'],
                    'metadata': {'run_id': run_id, 'task_name': task_name, 'operation_id': operation_id},
                }))
                if (handle.get('parent_session_id') != caller.session_id
                        or handle.get('correlation_id') != operation['correlation_id']
                        or not handle.get('subagent_id') or not handle.get('capability')):
                    raise ValueError('Host handle does not match the operation.')
            except Exception:
                # The host might have started the child before failing to return.
                # Never replay launch, including after a process restart.
                return self._update(operation, 'unknown', stop_revision)
            receipt = self._update(operation, 'waiting', stop_revision, handle=handle)
            if receipt['status'] != 'waiting':
                return receipt
        else:
            handle = (control.get('await') or {}).get('handle')
            if handle is None:
                # 'launching' alone cannot prove a process still owns the launch.
                return _receipt(snapshot, {**operation, 'status': 'unknown'})
        try:
            result = self.lifecycle.result(handle)
            if _record(result, 'terminal_state') != 'UNKNOWN' and _record(result, 'ready') is not True:
                waited = self.lifecycle.wait(handle, timeout_seconds=1)
                if _record(waited, 'timed_out') is True:
                    return self._update(operation, 'waiting', stop_revision)
                result = self.lifecycle.result(handle)
            state = _record(result, 'terminal_state')
            if state == 'UNKNOWN':
                return self._update(operation, 'unknown', stop_revision)
            if _record(result, 'ready') is not True:
                return self._update(operation, 'waiting', stop_revision)
            digest = _record(result, 'result_hash')
            if (_handle(_record(result, 'handle')) != handle or state not in TERMINAL
                    or not isinstance(digest, str) or not re.fullmatch(r'[a-f0-9]{64}', digest)):
                return self._update(operation, 'mismatched', stop_revision)
            summary = _record(result, 'summary')
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
            return self._update(operation, 'unknown', stop_revision)
        return self._update(operation, 'finished', stop_revision, receipt={
            'child_state': str(getattr(state, 'value', state)), 'result_hash': digest,
            **({'summary': summary[:32768]} if isinstance(summary, str) else {}),
        })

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
        return (cls._matches(snapshot, operation) and control.get('execution_allowed') is True
                and control.get('stop_revision') == stop_revision)

    def _update(self, operation, status, stop_revision, *, handle=None, receipt=None):
        for _ in range(8):
            snapshot = self.store.read(operation['run_id'])
            existing = _operation(snapshot, operation['operation_id'])
            if existing is None:
                raise ControlDenied('The persisted delegation operation is unavailable.')
            control, changes = snapshot['control'], {}
            current = self._matches(snapshot, operation)
            authorized = self._authorized(snapshot, operation, stop_revision)
            # Preserve the host handle even when stopped; a future explicit poll
            # can reconcile it. Results of revoked polls cannot clear Q.
            if existing['status'] == 'finished':
                return _receipt(snapshot, existing)
            if not current or (status == 'finished' and not authorized):
                event = {**operation, 'kind': 'await_late', 'status': status,
                         **({'result_hash': receipt['result_hash']} if receipt is not None else {})}
                if event in snapshot['decisions']:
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
                    changes[operation['task_name']] = 'R'
                    del control['await']
                elif handle is None and update == existing:
                    return _receipt(snapshot, existing)
            try:
                snapshot = self.store.commit(snapshot['run_id'], expected_revision=snapshot['revision'],
                                             task_states=changes, control=control, decision=event)
                return {**_receipt(snapshot, update), **({'status': 'late'} if event is not update else {})}
            except RunConflictError:
                continue
        raise RunConflictError('Delegation status could not be saved; poll the same operation_id, do not relaunch.')
