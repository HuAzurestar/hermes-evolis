"""Advisory Hermes host facts for continuation; never grant Run authority."""

import json
import sqlite3
import sys
from collections.abc import Callable
from contextlib import closing, suppress
from functools import partial
from hashlib import sha256
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Protocol

# Both layouts load the same source; type-check it at its source package path.
if TYPE_CHECKING or __package__ == 'evolis._plugin':
    from evolis.core.config.environment import wake_host_id as _configured_wake_host_id
    from evolis.gateway.approval_hooks import observe_approval_requests
    from evolis.train import staging
else:
    from .core.config.environment import wake_host_id as _configured_wake_host_id
    from .gateway.approval_hooks import observe_approval_requests
    from .train import staging

if __package__ == 'evolis._plugin':
    from ..trajectory_business import structured_error
else:
    from .trajectory_business import structured_error  # type: ignore[import-not-found]  # installed beside this module


def bind_pack(ctx: object, wake: object) -> None:
    """Only the trusted in-process host can provide ports; never read tool args or plugin config."""
    staging.install(wake, getattr(ctx, 'evolis_pack_hosts', None))


class _ConfigPoller(Protocol):
    def start(self) -> None: ...
    def close(self) -> None: ...


class _WakeSupervisor(Protocol):
    def supervise(self) -> None: ...
    def close(self) -> None: ...


def start_background_services(on_unload: Callable[[Callable[[], None]], object],
                              store: _ConfigPoller, wake: _WakeSupervisor) -> None:
    """Tie the Profile poller and wake supervisor to the plugin instance."""
    def close() -> None:
        try:
            wake.close()
        finally:
            store.close()

    on_unload(close)
    store.start()
    wake.supervise()



def wake_host_id() -> str:
    return _configured_wake_host_id()


def native_async_active(root, caller):
    """Read only the pinned host's delegation ledger, not its payloads or queue."""
    try:
        path = root / 'state.db'
        if path.is_symlink() or not path.is_file():
            return False
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.05)) as db:
            # A grouped dispatch can have multiple ledger rows. Any active unit,
            # or a finished unit still owed a host callback, owns the next turn.
            # The durable origin can differ from the spawning parent after rotation.
            # TUI and CLI dispatch can stamp the durable ID as the routing key.
            return db.execute('''
                SELECT 1 FROM async_delegations
                WHERE (parent_session_id = ? OR origin_session_id = ?)
                  AND origin_session IN (?, ?, '')
                  AND (state IN ('running', 'stalling', 'finalizing')
                       OR (delivery_state = 'pending' AND event_json IS NOT NULL))
                LIMIT 1
            ''', (caller.session_id, caller.session_id, caller.session_key, caller.session_id)).fetchone() is not None
    except (OSError, sqlite3.Error, ValueError):
        return False  # Missing database, legacy schema, or unavailable observer.


_MAX_PAYLOAD = 256 * 1024
_MAX_TURNS = 128
_MAX_SIGNALS = 64
_TRANSIENT_MODEL = ('timeout', 'server_error', 'overloaded')
_HUMAN_APPROVALS = ('once', 'session', 'always')
_APPROVAL_BLOCKS = ('denied', 'timeout', 'notify_failed', 'cancelled', 'interrupted')


def model_disconnect(reason, retryable, retry_count, max_retries):
    # Hermes emits the observer before incrementing the failed-attempt count.
    return (retryable is True and reason in _TRANSIENT_MODEL and type(retry_count) is int
            and type(max_retries) is int and 0 <= retry_count == max_retries - 1)


def approval_block(tool, result):
    """Allowlist native pre-execution guard envelopes, never scan stdout."""
    if tool not in ('terminal', 'execute_code'):
        return None
    if isinstance(result, str) and len(result) <= _MAX_PAYLOAD:
        try:
            result = json.loads(result)
        except (ValueError, RecursionError):
            return None
    if not isinstance(result, dict) or not isinstance(error := result.get('error'), str):
        return None
    return _code_approval(result, error) if tool == 'execute_code' else _terminal_approval(result, error)


def _code_approval(result, error):
    if (set(result) != {'status', 'error', 'tool_calls_made', 'duration_seconds', 'user_summary'}
            or result['status'] != 'error' or type(result['tool_calls_made']) is not int
            or result['tool_calls_made'] != 0 or type(result['duration_seconds']) not in (int, float)
            or result['duration_seconds'] != 0 or not isinstance(result['user_summary'], str)
            or not result['user_summary']):
        return None
    if error == 'BLOCKED: Failed to send execute_code approval request to user. Do NOT retry.':
        return 'notify_failed'
    if error.startswith(('BLOCKED: execute_code script timed out without user response.',
                         'BLOCKED: Action timed out without user response.')):
        return 'timeout'
    if error.startswith(('BLOCKED: execute_code script denied by user.',
                         'BLOCKED: User denied execute_code script execution (matched ',
                         'BLOCKED: User denied execute_code through the selected approval transport.')):
        return 'denied'
    return None


def _terminal_approval(result, error):
    if (result.get('status') != 'blocked'
            or result.get('exit_code') != -1 or result.get('output') != ''
            or type(result.get('exit_code')) is not int):
        return None
    if error == 'BLOCKED: Failed to send approval request to user. Do NOT retry.':
        return 'notify_failed'
    if error.startswith(('BLOCKED: User denied this command.', 'BLOCKED: User denied this command through ',
                         'BLOCKED: Command denied by the user.')):
        return 'denied'
    if error.startswith('BLOCKED: Command timed out without user response.'):
        return 'timeout'
    return None


def tui_retry_ready(root, caller):
    """Never queue retries into a busy, replaced, or peer host session."""
    server = sys.modules.get('tui_gateway.server')
    if server is None or not caller.session_key:
        return False
    with server._sessions_lock:
        session = next((row for row in server._sessions.values()
                        if row.get('session_key') == caller.session_key), {})
        home = session.get('profile_home')
        lock = session.get('history_lock')
        if (lock is None or home is None or Path(home).resolve() != root
                or getattr(session.get('agent'), 'session_id', None) != caller.session_id):
            return False
    with lock:
        return not any(session.get(key) for key in (
            'running', 'lazy', '_closing', '_finalized', 'queued_prompt', 'prompt_queue'))


def _terminal_failed(result):
    if isinstance(result, str) and len(result) <= _MAX_PAYLOAD:
        try:
            result = json.loads(result)
        except (ValueError, RecursionError):
            return False
    code = result.get('exit_code') if isinstance(result, dict) else None
    return type(code) is int and code != 0


def execution_failure(tool, status, error_type, error_message, receipt=(None, None)):
    # The host supplies status/error fields from the actual tool invocation.
    # Keep only a digest of the tool identity; never retain args or diagnostics.
    # Controlled task-tool failures are read from their scoped Run receipts.
    call_id, result = receipt
    if tool == 'terminal' and isinstance(call_id, str) and (
            _terminal_failed(result) or status == 'error' and structured_error(
                source=error_type, detail=error_message) in (None, 'tool_exec_error')):
        return 'terminal:' + sha256(call_id.encode('utf-8', errors='surrogatepass')).hexdigest()
    if (status == 'error' and isinstance(tool, str) and 0 < len(tool) <= 80
            and tool not in ('evolis_task_tool', 'clarify', 'browser_vault')
            and structured_error(source=error_type, detail=error_message) in (None, 'tool_exec_error')):
        return sha256(tool.encode('utf-8', errors='surrogatepass')).hexdigest()
    return None


def edit_fingerprint(tool, status, args, result):
    """Recognize positive native file-edit receipts, not arbitrary tool success.

    Files written by shell commands are covered by the worktree signal. Read
    tools and generic shell success cannot prove a change; their output, exit
    codes, timings, and call IDs never count as progress here.
    """
    if tool not in ('patch', 'write_file') or status != 'ok' or type(args) is not dict:
        return None
    if isinstance(result, str) and len(result) <= _MAX_PAYLOAD:
        try:
            result = json.loads(result)
        except (ValueError, RecursionError):
            return None
    if type(result) is not dict or result.get('error') or result.get('no_change') or result.get('success') is False:
        return None
    if tool == 'write_file':
        count = result.get('bytes_written')
        if type(count) is not int or count < 0 or result.get('verified') is False:
            return None
        fields = ('path', 'content')
    else:
        if result.get('success') is not True or not any(
                isinstance(result.get(key), list) and result[key]
                for key in ('files_modified', 'files_created', 'files_deleted')):
            return None
        mode = args.get('mode', 'replace')
        if mode not in ('replace', 'patch'):
            return None
        fields = ('patch',) if mode == 'patch' else ('path', 'old_string', 'new_string')
    values = [value for field in fields if type(value := args.get(field)) is str]
    if len(values) != len(fields) or sum(map(len, values)) > _MAX_PAYLOAD:
        return None
    if not values[0] or (tool == 'patch' and len(fields) == 3 and values[1] == values[2]):
        return None
    operation = [tool, fields, values, args.get('replace_all') is True if tool == 'patch' and len(fields) == 3 else False]
    # Persist only an operation digest, independent of result text, IDs, and timings.
    return sha256(json.dumps(operation, ensure_ascii=True).encode('ascii')).hexdigest()


class TurnToolProgress:
    def __init__(self):
        self._lock = Lock()
        self._turns = {}

    def record(self, caller, turn_id, signal):
        key = (caller.session_id, caller.session_key, turn_id)
        with self._lock:
            if key not in self._turns and len(self._turns) >= _MAX_TURNS:
                self._turns.pop(next(iter(self._turns)))  # interrupted turns may not finalize
            signals = self._turns.setdefault(key, set())
            if len(signals) < _MAX_SIGNALS:
                signals.add(signal)

    def take(self, caller, turn_id):
        with self._lock:
            return tuple(sorted(self._turns.pop((caller.session_id, caller.session_key, turn_id), ())))

    def clear_session(self, session_id):
        with self._lock:
            for key in tuple(self._turns):
                if key[0] == session_id:
                    self._turns.pop(key)


def _main_turn(facts):
    turn = facts.get('turn_id')
    if (not facts.get('parent_session_id') and isinstance(turn, str)
            and turn.strip() and turn != 'unknown' and not turn.endswith(':side_question')):
        return turn
    return None


def _operation_digest(tool, args):
    if not isinstance(tool, str) or not isinstance(args, dict):
        return None
    try:
        encoded = json.dumps([tool, args], sort_keys=True, ensure_ascii=True)
    except (ValueError, TypeError, RecursionError):
        return None
    return sha256(encoded.encode('ascii')).hexdigest() if len(encoded) <= _MAX_PAYLOAD else None


class HostRecovery:
    """Translate live Hermes receipts; the core makes the scope and persistence decisions."""

    def __init__(self, ctx, service, continuation, *, caller, errors):
        self.ctx = ctx
        self.service = service
        self.continuation = continuation
        self.core = continuation.recovery
        self.caller = caller
        self.errors = errors
        self.approval_lock = Lock()
        self.invocations = {}
        self.approved = TurnToolProgress()
        self.model_failures = TurnToolProgress()
        observe_approval_requests(ctx, self.approval_start, self.approval_request)
        ctx.register_hook('post_approval_response', self.approval_response)
        ctx.register_hook('api_request_error', partial(self.model, True))
        ctx.register_hook('post_api_request', partial(self.model, False))
        ctx.register_hook('on_session_end', self.interrupted)

    def _approval_key(self, facts):
        turn, call = _main_turn(facts), facts.get('tool_call_id')
        if not turn or not isinstance(call, str) or not call or call == 'unknown':
            return None
        with suppress(PermissionError):
            caller = self.caller(facts.get('session_id'))
            if caller.session_key and facts.get('session_key') in (None, caller.session_key):
                return caller, turn, call
        return None

    def approval_start(self, **facts):
        key, tool = self._approval_key(facts), facts.get('tool_name')
        if key is None or not isinstance(tool, str) or not tool:
            return
        with suppress(*self.errors):
            caller = key[0]
            scope = self.core.approval_scope(self.service.bound_run(caller), caller)
            if scope is not None:
                with self.approval_lock:
                    if key not in self.invocations and len(self.invocations) >= _MAX_TURNS * _MAX_SIGNALS:
                        self.invocations.pop(next(iter(self.invocations)))
                    self.invocations.setdefault(key, (scope, tool, None))

    def approval_request(self, **facts):
        key = self._approval_key(facts)
        if key is not None:
            with self.approval_lock:
                if ((entry := self.invocations.get(key)) and entry[2] is None
                        and _approval_pattern(entry[1], facts)):
                    self.invocations[key] = (*entry[:2], 'waiting')

    def approval_response(self, **facts):
        key, choice = self._approval_key(facts), facts.get('choice')
        outcomes = (*_HUMAN_APPROVALS, 'deny', 'timeout', 'cancelled', 'interrupted', 'notify_failed')
        if key is None or choice not in outcomes:
            return
        with self.approval_lock:
            if ((entry := self.invocations.get(key)) and entry[2] == 'waiting'
                    and _approval_pattern(entry[1], facts)):
                self.invocations[key] = (*entry[:2], 'denied' if choice == 'deny' else choice)

    def model(self, failed, **facts):
        if not (turn := _main_turn(facts)):
            return
        with suppress(*self.errors):
            caller = self.caller(facts.get('session_id'))
            if failed and model_disconnect(*(facts.get(key) for key in (
                    'reason', 'retryable', 'retry_count', 'max_retries'))):
                self.core.suspend(self.service.bound_run(caller), caller, turn)
                self.model_failures.record(caller, turn, 'suspended')
            elif not failed:
                signals = self.model_failures.take(caller, turn)
                if signals or facts.get('interrupted'):
                    self.core.settle(self.service.bound_run(caller), turn)

    def interrupted(self, **facts):
        with self.approval_lock:
            for key in tuple(self.invocations):
                if (key[0].session_id, key[1]) == (facts.get('session_id'), facts.get('turn_id')):
                    self.invocations.pop(key)
        if facts.get('interrupted'):
            self.model(False, **facts)

    def finish(self, caller, turn, **facts):
        if not self.model_failures.take(caller, turn):
            approvals = self.approved.take(caller, turn)
            scope = self.core.approval_scope(self.service.bound_run(caller), caller) if approvals else None
            self.continuation.finish(caller, turn, approved_operations=tuple(
                (owner.hold_revision, digest) for owner, digest in approvals if owner == scope), **facts)

    def approval_receipt(self, caller, ids, result, operation):
        turn, call = ids
        tool, args, status = operation
        native = approval_block(tool, result)
        key = (caller, turn, call)
        with self.approval_lock:
            entry = self.invocations.get(key)
            if not entry or entry[1] != tool or entry[2] == 'finished':
                return native is not None
            self.invocations[key] = (*entry[:2], 'finished')
        scope, _, choice = entry
        blocked = choice if choice in _APPROVAL_BLOCKS else native
        if not blocked and choice not in _HUMAN_APPROVALS:
            return False
        snapshot = self.service.bound_run(caller)
        if blocked:
            receipt = (blocked, _operation_digest(tool, args))
            if self.core.approval_block(snapshot, caller, ids, receipt, scope=scope):
                notify_stalled(self.service.profile_root, caller, approval=True)
            return True
        if (choice in _HUMAN_APPROVALS and status == 'ok' and self.core.approval_scope(snapshot, caller) == scope
                and (digest := _operation_digest(tool, args))):
            self.approved.record(caller, turn, (scope, digest))
        return False

    def wake(self, snapshot):
        manager = getattr(self.ctx, '_manager', None)
        if manager is None or not getattr(manager, 'has_tui_message_injector', False):
            return False
        root = self.service.profile_root
        return self.core.wake(
            snapshot, lambda caller: tui_retry_ready(root, caller) and not native_async_active(root, caller),
            lambda text, *, session_key: manager.inject_tui_message(
                session_key=session_key, content=text, plugin_id=self.ctx.plugin_id))

    def wake_or(self, snapshot, fallback):
        if not self.wake(snapshot):
            fallback(snapshot)


def _approval_pattern(tool, facts):
    # A nested terminal prompt inside a script is not consent for the script itself.
    return tool != 'execute_code' or facts.get('pattern_key') == 'execute_code'


def notify_stalled(root, caller, *, active=True, approval=False):
    """Present a read-only notice to the calling TUI; never inject a turn."""
    try:
        from gateway.session_context import _bound_session_value
        sid = _bound_session_value('HERMES_UI_SESSION_ID')
        server = sys.modules.get('tui_gateway.server')  # Never start a host to deliver a notice.
        if not isinstance(sid, str) or not sid or not caller.session_key or server is None:
            return
        with server._sessions_lock:
            session = server._sessions.get(sid) or {}
            agent = session.get('agent')
            home = session.get('profile_home')
            if (session.get('session_key') != caller.session_key
                    or getattr(agent, 'session_id', None) != caller.session_id
                    or (home is not None and Path(home).resolve() != root)):
                return
            emit = getattr(agent, 'notice_callback' if active else 'notice_clear_callback', None)
        if callable(emit):
            if not active:
                emit('evolis.stalled')
                return
            from agent.credits_tracker import AgentNotice
            text = ('Hermes did not approve the tool call. Evolis paused automatic continuation. '
                    'Do not reroute the action; a fresh request can use the original Hermes approval path.'
                    if approval else 'Evolis paused automatic continuation after turns without progress. '
                    'The Task is unchanged. Check the current Run before continuing.')
            emit(AgentNotice(text=text,
                             level='warn', kind='sticky', key='evolis.stalled'))
    except Exception:
        # Optional host surface. The Run already retains the authoritative alert.
        pass
