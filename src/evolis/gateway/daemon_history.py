"""Bounded receipts for Profile daemon ingress, never a lease or a replay source.

Only the lifecycle owner starts a generation. A committed begin with no finish is
an observation, not proof of a still-running call. Live statistics additionally
require the PID from a fresh, authenticated daemon sample; no cached PID is probed.
"""

import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from time import time
from uuid import uuid4

from evolis.gateway.history_model import Call, digest, identifier, stamp
from evolis.gateway.history_sources import Sources

__all__ = ['DaemonHistory', 'Ingress', 'daemon_calls', 'live_ingress']

_JOURNAL = 'evolis/gateway/daemon.sqlite3'
_LIMIT = 2048
_HOOKS = frozenset({'pre_llm_call', 'post_llm_call', 'pre_tool_call', 'post_tool_call'})
_TOOLS = frozenset({
    'evolis_list', 'evolis_ask', 'evolis_checkout', 'evolis_record_evidence', 'evolis_run',
    'evolis_issue_search', 'evolis_multica_read', 'evolis_logout', 'evolis_await_tool',
    'evolis_multica_review_await', 'evolis_task_tool',
})
_HOST_HOOKS = _HOOKS | {
    'on_session_start', 'on_session_end', 'on_session_finalize', 'on_session_reset',
    'pre_api_request', 'post_api_request', 'api_request_error', 'post_compaction',
    'pre_approval_request', 'post_approval_response', 'on_human_input_request', 'on_human_input_resolved',
    'subagent_start', 'subagent_stop',
}
# The dispatcher normalizes host.forward hook/tool calls to their business method.
_NAMES = {
    'hook.event': _HOST_HOOKS,
    'tool.proxy': _TOOLS,
    'host.forward': _HOST_HOOKS | _TOOLS | {'llm_request', 'open', 'close'},
}
_OUTCOMES = {'success': 'RPC 处理成功', 'error': 'RPC 处理异常', 'unknown': '结果未知', 'denied': '已拒绝'}


def _check_files(path: Path) -> None:
    # Check both fixed path components without following a redirect (even a loop).
    if path.parent.parent.is_symlink() or path.parent.is_symlink():
        raise ValueError('Redirected daemon history directory')
    for ext in ('', '-journal', '-shm', '-wal'):
        try:
            info = Path(str(path) + ext).lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('Invalid daemon history file')


@contextmanager
def _transaction(path: Path, *, create: bool = False) -> Iterator[sqlite3.Connection]:
    _check_files(path)
    if create:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    uri = path.as_uri() + ('?mode=rwc' if create else '?mode=rw')
    with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        yield db


class DaemonHistory:
    """One generation per daemon. Superseded writers cannot update the new generation."""

    def __init__(self, profile_root: Path) -> None:
        self.path = profile_root.resolve() / _JOURNAL
        self._generation = ''

    def start(self, owner: bool) -> None:
        if type(owner) is not bool:
            raise ValueError('Invalid daemon owner flag')
        generation = uuid4().hex
        with _transaction(self.path, create=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS worker(
                slot INTEGER PRIMARY KEY CHECK(slot=1), generation TEXT NOT NULL,
                pid INTEGER NOT NULL, owner INTEGER NOT NULL, received INTEGER NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS ingress(
                token TEXT PRIMARY KEY, generation TEXT NOT NULL, owner INTEGER NOT NULL,
                method TEXT NOT NULL, name TEXT NOT NULL, run_id TEXT, started REAL NOT NULL,
                finished REAL, outcome TEXT)""")
            db.execute('INSERT OR REPLACE INTO worker VALUES(1,?,?,?,0)', (generation, os.getpid(), owner))
        self._generation = generation

    def begin(self, method: str, name: str, run_id: str | None) -> str:
        # Do not count discovery, status/identity probes or unrecognized peer text.
        if not self._generation or name not in _NAMES.get(method, ()):
            return ''
        token = uuid4().hex
        with _transaction(self.path) as db:
            inserted = db.execute("""INSERT INTO ingress(token,generation,owner,method,name,run_id,started)
                SELECT ?,generation,owner,?,?,?,? FROM worker WHERE generation=?""",
                (token, method, name, identifier(run_id), time(), self._generation))
            if not inserted.rowcount:
                return ''
            db.execute('UPDATE worker SET received=received+1')
            db.execute('DELETE FROM ingress WHERE rowid <= (SELECT rowid FROM ingress ORDER BY rowid DESC '
                       'LIMIT 1 OFFSET ?)', (_LIMIT,))
        return token

    def finish(self, token: str, outcome: str) -> None:
        if not self._generation or not identifier(token):
            return
        with _transaction(self.path) as db:
            db.execute("""UPDATE ingress SET finished=?, outcome=? WHERE token=? AND finished IS NULL
                AND generation=? AND generation IN (SELECT generation FROM worker)""",
                (time(), outcome if outcome in _OUTCOMES else 'unknown', token, self._generation))

    def close(self) -> None:
        if self._generation:
            with _transaction(self.path) as db:
                db.execute('DELETE FROM worker WHERE generation=?', (self._generation,))
            self._generation = ''


@dataclass(frozen=True)
class Ingress:
    owner: bool
    received: int


def live_ingress(root: Path, pid: int) -> Ingress | None:
    """Join the currently responding worker only; missing is not zero or non-owner."""
    src = Sources(root.resolve(), '', '', '')
    query = 'SELECT owner,received FROM worker WHERE slot=1 AND pid=?'
    with src.isolate():
        _check_files(src.root / _JOURNAL)
        for owner, received in src.rows(_JOURNAL, query, (pid,)):
            if type(owner) is int and owner in (0, 1) and type(received) is int and received >= 0:
                return Ingress(bool(owner), received)
    return None


def _project(profile: str, row: sqlite3.Row) -> Call:
    method, name, owner = row['method'], row['name'], row['owner']
    token = identifier(row['token'])
    if not token or name not in _NAMES.get(method, ()) or owner not in (0, 1):
        raise ValueError('Invalid daemon receipt')
    started, finished, outcome = row['started'], row['finished'], row['outcome']
    if not stamp(started) or (finished is None) != (outcome is None):
        raise ValueError('Incomplete daemon receipt')
    call = Call(digest(profile, 'daemon.rpc', token), 'gateway', 'daemon.rpc', f'{method} · {name}',
                'RPC 客户端', 'Evolis Daemon', identifier(row['run_id']), transport='Unix RPC',
                status='已接收 · 结果未知')
    call.add(started, method, 'owner' if owner else 'non_owner')
    if finished is not None:
        if not stamp(finished):
            raise ValueError('Invalid daemon receipt time')
        call.status = _OUTCOMES[outcome]
        # A dispatch result does not prove delivery to the peer or a Task outcome.
        replace(call, caller=call.executor).add(finished, 'Daemon 处理结果', outcome)
    return call


def daemon_calls(src: Sources) -> None:
    _check_files(src.root / _JOURNAL)
    query = """SELECT token,owner,method,name,run_id,started,finished,outcome
        FROM ingress ORDER BY rowid DESC"""
    # Release the reader lock before validating/projecting up to the bounded row budget.
    for row in list(src.rows(_JOURNAL, query)):
        with src.isolate():
            src.calls.append(_project(src.profile, row))
