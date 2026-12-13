"""A separate Profile journal. Terminal readback and its outbox entry commit together."""

import json
import sqlite3
from collections.abc import Generator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .model import AwaitReadback, AwaitSpec, CircuitPolicy, RetryPolicy

__all__ = ['AwaitState', 'AwaitStore', 'WakeRequest']


@dataclass(frozen=True)
class AwaitState:
    spec: AwaitSpec
    started_at: float
    due_at: float
    revision: int = 0
    started: bool = False
    errors: tuple[dict[str, str], ...] = ()
    readback: AwaitReadback | None = None
    identity: dict[str, str] = field(default_factory=dict[str, str])

    @property
    def phase(self) -> str:
        return 'AWAITING' if self.readback is None else self.readback.outcome.upper()


@dataclass(frozen=True)
class WakeRequest:
    await_id: str
    readback: AwaitReadback
    scope: dict[str, str] = field(default_factory=dict[str, str])


def _encode(state: AwaitState) -> str:
    return json.dumps(asdict(state), allow_nan=False, sort_keys=True)


def _decode(payload: str) -> AwaitState:
    data = json.loads(payload)
    spec = data.pop('spec')
    spec['retry_policy'] = RetryPolicy(**spec['retry_policy'])
    spec['circuit_policy'] = CircuitPolicy(**spec['circuit_policy'])
    result = data.pop('readback')
    if result is not None:
        result['errors'] = tuple(result['errors'])
    data['errors'] = tuple(data['errors'])
    return AwaitState(spec=AwaitSpec(**spec), readback=AwaitReadback(**result) if result else None, **data)


class AwaitStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.touch(mode=0o600, exist_ok=True)
        with self._db() as db:
            db.execute('CREATE TABLE IF NOT EXISTS awaits (id TEXT PRIMARY KEY, revision INTEGER NOT NULL, '
                       'payload TEXT NOT NULL, due_at REAL)')
            db.execute('CREATE TABLE IF NOT EXISTS wake_requests (id TEXT PRIMARY KEY REFERENCES awaits(id), '
                       'acknowledged INTEGER NOT NULL DEFAULT 0)')
            db.execute('CREATE TABLE IF NOT EXISTS retired_wakes (id TEXT PRIMARY KEY REFERENCES awaits(id), '
                       'reason TEXT NOT NULL, run_revision INTEGER NOT NULL)')
            db.execute('CREATE INDEX IF NOT EXISTS await_due ON awaits(due_at, id)')

    @classmethod
    def for_profile(cls, profile_root: Path) -> 'AwaitStore':
        return cls(profile_root / 'evolis' / 'await_engine' / 'awaits.sqlite3')

    @contextmanager
    def _db(self) -> Generator[sqlite3.Connection, None, None]:
        with closing(sqlite3.connect(self.path)) as db, db:
            yield db

    def _read(self, db: sqlite3.Connection, await_id: str) -> AwaitState:
        row = db.execute('SELECT payload FROM awaits WHERE id = ?', (await_id,)).fetchone()
        if row is None:
            raise KeyError(await_id)
        return _decode(row[0])

    def read(self, await_id: str) -> AwaitState:
        with self._db() as db:
            return self._read(db, await_id)

    def create(self, state: AwaitState) -> AwaitState:
        with self._db() as db:
            db.execute('INSERT OR IGNORE INTO awaits (id, revision, payload, due_at) VALUES (?, 0, ?, ?)',
                       (state.spec.await_id, _encode(state), state.due_at))
            current = self._read(db, state.spec.await_id)
            if current.spec != state.spec:
                raise ValueError('Await ID is already bound to a different spec or scope.')
            return current

    def commit(self, state: AwaitState) -> AwaitState:
        with self._db() as db:
            await_id = state.spec.await_id
            due = state.due_at if state.readback is None else None
            changed = db.execute('UPDATE awaits SET revision = ?, payload = ?, due_at = ? '
                                 'WHERE id = ? AND revision = ? AND due_at IS NOT NULL',
                                 (state.revision, _encode(state), due, await_id, state.revision - 1)).rowcount
            if changed and state.readback is not None:
                db.execute('INSERT INTO wake_requests (id) VALUES (?)', (await_id,))
            return self._read(db, await_id)

    def due(self, now: float, *, limit: int = 100) -> list[str]:
        """Discover unfinished waits after a restart without provider or host state."""
        if limit <= 0:
            raise ValueError('Poll limit must be positive.')
        with self._db() as db:
            rows = db.execute('SELECT id FROM awaits WHERE due_at <= ? ORDER BY due_at, id LIMIT ?', (now, limit))
            return [str(await_id) for (await_id,) in rows]

    def pending_wakes(self, *, limit: int = 100) -> list[WakeRequest]:
        if limit <= 0:
            raise ValueError('Wake limit must be positive.')
        with self._db() as db:
            rows = db.execute('SELECT a.payload FROM wake_requests w JOIN awaits a ON a.id = w.id '
                              'WHERE w.acknowledged = 0 ORDER BY w.rowid LIMIT ?', (limit,))
            wakes: list[WakeRequest] = []
            for (payload,) in rows:
                state = _decode(payload)
                if state.readback is None:
                    raise ValueError('Invalid wake entry without readback.')
                wakes.append(WakeRequest(state.spec.await_id, state.readback, state.spec.scope))
            return wakes

    def pending_states(self) -> Generator[AwaitState, None, None]:
        """Walk the outbox without holding a lock across handoff or starving later owners."""
        cursor = 0
        while True:
            with self._db() as db:
                rows = db.execute('SELECT w.rowid, a.payload FROM wake_requests w JOIN awaits a ON w.id = a.id '
                                  'WHERE w.acknowledged = 0 AND w.rowid > ? ORDER BY w.rowid LIMIT 100',
                                  (cursor,)).fetchall()
            if not rows:
                return
            cursor = rows[-1][0]
            for _, payload in rows:
                yield _decode(payload)

    def retire_wake(self, await_id: str, reason: str, revision: int) -> None:
        """Archive a fenced request with its ledger revision, never as a successful delivery."""
        with self._db() as db:
            if db.execute('DELETE FROM wake_requests WHERE id = ? AND acknowledged = 0', (await_id,)).rowcount:
                db.execute('INSERT INTO retired_wakes VALUES (?, ?, ?)', (await_id, reason, revision))

    def retirement(self, await_id: str) -> tuple[str, int] | None:
        with self._db() as db:
            return db.execute('SELECT reason, run_revision FROM retired_wakes WHERE id = ?', (await_id,)).fetchone()

    def acknowledge_wake(self, await_id: str) -> bool:
        """Confirm durable handoff to the unique delivery owner, not host admission or turn consumption."""
        with self._db() as db:
            return bool(db.execute('UPDATE wake_requests SET acknowledged = 1 WHERE id = ? AND acknowledged = 0',
                                   (await_id,)).rowcount)
