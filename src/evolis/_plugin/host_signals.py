"""Advisory Hermes host facts for continuation; never grant Run authority."""

import json
import sqlite3
import sys
from collections.abc import Callable
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Protocol

# Both layouts load the same source; type-check it at its source package path.
if TYPE_CHECKING or __package__ == 'evolis._plugin':
    from evolis.core.config.environment import environment_value
else:
    from .core.config.environment import environment_value

if __package__ == 'evolis._plugin':
    from ..trajectory_business import structured_error
else:
    from .trajectory_business import structured_error  # type: ignore[import-not-found]  # installed beside this module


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
    """Read the launcher-supplied host identity without granting authority."""
    return environment_value('EVOLIS_WAKE_HOST_ID', '')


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


def execution_failure(tool, status, error_type, error_message):
    # The host supplies status/error fields from the actual tool invocation.
    # Keep only a digest of the tool identity; never retain args or diagnostics.
    # Controlled task-tool failures are read from their scoped Run receipts.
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


def notify_stalled(root, caller, *, active=True):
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
            emit(AgentNotice(text='Evolis paused automatic continuation after turns without progress. '
                                 'The Task is unchanged. Check the current Run before continuing.',
                             level='warn', kind='sticky', key='evolis.stalled'))
    except Exception:
        # Optional host surface. The Run already retains the authoritative alert.
        pass
