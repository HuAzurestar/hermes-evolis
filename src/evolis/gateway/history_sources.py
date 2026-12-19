"""Bounded reads of independently committed Profile journals; never run their writer constructors."""

import json
import sqlite3
from collections import defaultdict
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from evolis.core.trajectory.trajectory import INDEX_VERSION
from evolis.gateway.history_model import Call, code, digest, identifier, stamp
from evolis.gateway.ledger import Owner

__all__ = ['Sources', 'indexed', 'journals', 'ledger']

_LIMIT = 2048
_SIZE = 262144
_ERRORS = (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError, sqlite3.Error)


@dataclass
class Sources:
    root: Path
    profile: str
    since: str
    until: str
    partial: bool = False
    truncated: bool = False
    times: dict[tuple, str] = field(default_factory=dict)
    waits: dict[str, dict] = field(default_factory=dict)
    wakes: dict[tuple, list[dict]] = field(default_factory=lambda: defaultdict(list))
    calls: list[Call] = field(default_factory=list)

    @contextmanager
    def isolate(self):
        try:
            yield
        except _ERRORS:
            self.partial = True

    def safe(self, path: Path) -> bool:
        if path.resolve() != path.absolute():
            self.partial = True
            return False
        return path.is_file()

    def rows(self, name: str, query: str, args=()) -> Iterator[sqlite3.Row]:
        with self.isolate():
            path = self.root / name
            if not self.safe(path):
                return
            with closing(_open(path)) as db:
                db.execute('BEGIN')
                if (name == 'trajectory/index.sqlite3'
                        and db.execute('PRAGMA user_version').fetchone()[0] != INDEX_VERSION):
                    self.partial = True
                    return
                if name == 'evolis/storage.sqlite3' and not db.execute(
                        "SELECT 1 FROM sqlite_master WHERE name IN ('gateway_operations','gateway_events')").fetchone():
                    return
                for i, row in enumerate(db.execute(query, args)):
                    if i >= _LIMIT:
                        self.truncated = True
                        break
                    yield row


def _open(path: Path) -> sqlite3.Connection:
    # A closed WAL database opened with mode=ro alone can still create -wal/-shm.
    wal, shm, journal = (Path(str(path) + suffix) for suffix in ('-wal', '-shm', '-journal'))
    if any(p.is_symlink() for p in (wal, shm, journal)):
        raise ValueError('invalid journal')
    options = '?mode=ro'
    with path.open('rb') as stream:
        wal_mode = stream.read(19)[18:] == bytes([2])
    if wal_mode and not wal.exists() and not shm.exists():
        options += '&immutable=1'
    elif wal_mode and not (wal.is_file() and shm.is_file()):
        raise ValueError('incomplete WAL')
    db = sqlite3.connect(path.as_uri() + options, uri=True, timeout=0.05)
    db.row_factory = sqlite3.Row
    return db


_LEDGER = """
    WITH recent AS (SELECT operation_id, MAX(recorded_at) AS at FROM gateway_events
        GROUP BY operation_id HAVING at BETWEEN ? AND ? ORDER BY at DESC, operation_id LIMIT 2049)
    SELECT o.operation_id, o.owner, o.state, e.kind, e.recorded_at FROM recent r
    JOIN gateway_operations o USING(operation_id) JOIN gateway_events e USING(operation_id)
    ORDER BY r.at DESC, r.operation_id, e.seq
"""
_PHASES = {'WAITING': '登记等待', 'READY': '回执就绪', 'SUBMIT_INTENT': '提交意图',
           'ADMITTED': '宿主接纳', 'CONSUMED': '原 Run 消费', 'REJECTED': '投递被拒', 'FENCED': '所有权隔离'}


def ledger(src: Sources) -> None:
    bounds = tuple(_epoch(x) for x in (src.since, src.until))
    calls: dict[str, Call] = {}
    for row in src.rows('evolis/storage.sqlite3', _LEDGER, bounds):
        with src.isolate():
            owner = Owner(**json.loads(row['owner']))
            key = identifier(row['operation_id'])
            if not key or owner.profile != src.profile:
                continue
            if key not in calls:
                status = _PHASES.get(row['state'], '结果未知')
                calls[key] = Call(digest(src.profile, 'ledger', key), 'gateway', 'gateway_events', '网关唤醒交接',
                                  'Gateway', 'Hermes', owner.run_id, owner.task_name,
                                  owner.issue_url.rsplit('/', 1)[-1], status=status)
            kind = row['kind']
            call = calls[key]
            if kind in ('ADMITTED', 'REJECTED', 'CONSUMED'):
                call.reply(row['recorded_at'], _PHASES[kind], kind)
            else:
                call.local(row['recorded_at'], _PHASES.get(kind, '未知'), kind if kind in _PHASES else None)
    src.calls.extend(calls.values())


def _epoch(value: str) -> float:
    return datetime.fromisoformat(value).timestamp()


def journals(src: Sources) -> None:
    for key, raw in src.rows('evolis/await_engine/awaits.sqlite3',
                             'SELECT id, payload FROM awaits ORDER BY rowid DESC'):
        with src.isolate():
            if len(raw) > _SIZE:
                src.partial = True
                continue
            item = json.loads(raw)
            if item['spec']['await_id'] == key:
                src.waits[key] = item
            else:
                src.partial = True
    for run, delivery, scope, raw in src.rows('evolis/wake.sqlite3',
            'SELECT run_id, delivery_id, transport_scope, facts FROM wake_attempts ORDER BY rowid DESC'):
        with src.isolate():
            facts = json.loads(raw)
            if (identifier(run) and identifier(delivery) and facts.get('delivery_id') == delivery
                    and facts.get('transport_scope') == scope
                    and facts.get('kind') in ('external_wake_attempt', 'clarify_wake_attempt')):
                src.wakes[run, delivery].append(facts)
            else:
                src.partial = True


_OBSERVATIONS = """
    SELECT event_id, kind, run_id, session_id, turn_id, tool_call_id, claim_id, task,
           outcome, error_kind, observed_at, trajectory_id FROM events
    WHERE observed_at BETWEEN ? AND ? AND (
      (track='agent' AND agent_runtime='hermes' AND kind IN ('approval.requested','approval.resolved')) OR
      (track='evolis' AND provider='multica' AND kind='child.span'))
    ORDER BY observed_at DESC, offset DESC
"""
_TIMES = """
    SELECT run_id, kind, revision, observed_at FROM events WHERE track='evolis'
    AND kind IN ('run.external_operation_started','run.external_operation_finished','run.stalled_alert',
      'run.continuation_offer','run.await_operation','run.run_abort_wait','task_tool.finished')
    AND observed_at BETWEEN ? AND ? ORDER BY observed_at DESC, offset DESC
"""


def _approval(src: Sources, row: sqlite3.Row, calls: dict) -> None:
    scope = tuple(row[k] for k in ('session_id', 'turn_id', 'tool_call_id'))
    identity = scope if all(isinstance(v, str) and v.strip() and v != 'unknown' for v in scope) else (row['event_id'],)
    key = digest(src.profile, 'approval', row['run_id'], row['claim_id'], *identity)
    if key not in calls:
        calls[key] = Call(key, 'hermes', 'Hermes Hook', '宿主审批', 'Hermes', '审批端', row['run_id'],
                          (row['task'] or '').partition('@')[0])
    call = calls[key]
    if row['kind'] == 'approval.requested':
        call.status = '已请求 · 结果未知'
        call.add(row['observed_at'], '请求审批', 'approval.requested')
    else:
        outcomes = {'ok': '已许可', 'denied': '已拒绝', 'interrupted': '已中断'}
        call.status = outcomes.get(row['outcome'], '已响应 · 结果未知')
        call.reason = code(row['error_kind'])
        call.reply(row['observed_at'], '审批响应', call.status, reason=call.reason)


def indexed(src: Sources) -> None:
    path = 'trajectory/index.sqlite3'
    if (src.root / 'trajectory/events.jsonl').is_file() and not src.safe(src.root / path):
        src.partial = True
    bounds = (src.since, src.until)
    for run, kind, revision, at in src.rows(path, _TIMES, bounds):
        if value := stamp(at):
            src.times[run, kind, revision] = value
    calls: dict[str, Call] = {}
    for row in reversed(list(src.rows(path, _OBSERVATIONS, bounds))):
        with src.isolate():
            if row['kind'] != 'child.span':
                _approval(src, row, calls)
                continue
            key = digest(src.profile, 'span', row['run_id'], row['trajectory_id'])
            outcome = {'ok': '执行完成', 'error': '执行异常', 'interrupted': '执行中断'}.get(row['outcome'], '未知')
            call = Call(key, 'multica', 'child.span', '委派执行回执', 'Evolis', 'Multica', row['run_id'],
                        (row['task'] or '').partition('@')[0], status=outcome)
            call.reply(row['observed_at'], '执行状态回读', outcome)
            calls[key] = call
    src.calls.extend(calls.values())
