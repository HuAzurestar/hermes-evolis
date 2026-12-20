"""Profile outbox for Multica. Only fixed codes, opaque identities and digests are durable.

Separate from the Run reservation: a missing response never releases either fence.
The relocated plugin has no storage migrations, so keep this outbox independently readable.
"""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from time import time
from uuid import uuid4

__all__ = ['JOURNAL', 'Operation', 'digest']

JOURNAL = 'evolis/gateway/multica.sqlite3'


def digest(*parts: object) -> str:
    return sha256(json.dumps(parts, separators=(',', ':')).encode()).hexdigest()


@contextmanager
def _transaction(root: Path) -> Iterator[sqlite3.Connection]:
    path = root.resolve() / JOURNAL
    if path.resolve() != path or any(Path(str(path) + suffix).is_symlink()
                                     for suffix in ('-journal', '-shm', '-wal')):
        raise ValueError('Redirected Multica outbox')
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        db.execute("""CREATE TABLE IF NOT EXISTS operations(
            id TEXT PRIMARY KEY, purpose TEXT NOT NULL, owner TEXT, state TEXT NOT NULL,
            receipt TEXT, updated REAL NOT NULL)""")
        db.execute('CREATE INDEX IF NOT EXISTS recent ON operations(updated DESC, id)')
        db.execute("""CREATE TABLE IF NOT EXISTS events(
            seq INTEGER PRIMARY KEY, op TEXT NOT NULL, kind TEXT NOT NULL, reason TEXT, at REAL NOT NULL,
            UNIQUE(op,kind))""")
        yield db


def _event(db: sqlite3.Connection, key: str, kind: str, reason: str | None, now: float) -> None:
    db.execute('INSERT INTO events(op,kind,reason,at) VALUES(?,?,?,?)', (key, kind, reason, now))


@dataclass(frozen=True)
class Operation:
    root: Path
    purpose: str
    owner: str | None
    key: str
    write: bool

    @classmethod
    def begin(cls, root: Path, purpose: str, owner: str | None, write_key: str | None) -> 'Operation':
        key = write_key or digest(uuid4().hex)
        state = 'OUTCOME_UNKNOWN' if write_key else 'READING'
        with _transaction(root) as db:
            now = time()
            inserted = db.execute('INSERT OR IGNORE INTO operations VALUES (?,?,?,?,NULL,?)',
                                  (key, purpose, owner, state, now))
            if not inserted.rowcount:
                raise ValueError('Multica write already reserved; read back the original target. No repeat.')
            _event(db, key, 'SUBMIT_INTENT' if write_key else 'READ_INTENT', None, now)
        return cls(root, purpose, owner, key, bool(write_key))

    def complete(self, reason: str | None = None, receipt: str | None = None) -> None:
        if reason:
            state = 'OUTCOME_UNKNOWN' if self.write else 'FAILED'
        else:
            state = 'ACKNOWLEDGED' if self.write else 'READ_OK'
        with _transaction(self.root) as db:
            now = time()
            changed = db.execute("""UPDATE operations SET state=?,receipt=?,updated=? WHERE id=?
                AND state IN ('READING','OUTCOME_UNKNOWN')""", (state, receipt, now, self.key))
            if changed.rowcount:
                _event(db, self.key, state, reason, now)

    def reconcile(self, matches: dict[str, str]) -> None:
        # A concurrent read can beat the original submit response. A late
        # failure must never regress a verified receipt to OUTCOME_UNKNOWN.
        if not matches:
            return
        with _transaction(self.root) as db:
            for key, receipt in matches.items():
                now = time()
                changed = db.execute("""UPDATE operations SET state='RECONCILED',receipt=?,updated=?
                    WHERE id=? AND state IN ('OUTCOME_UNKNOWN','ACKNOWLEDGED')
                    AND (receipt IS NULL OR receipt=?)""", (receipt, now, key, receipt))
                if changed.rowcount:
                    _event(db, key, 'RECONCILED', None, now)
