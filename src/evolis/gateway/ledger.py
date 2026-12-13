"""Profile-local, monotone outbox. No provider payloads or route secrets."""

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from time import time
from urllib.parse import urlsplit

from evolis.core.config.profile import valid_name
from evolis.storage.database import Database

__all__ = ['Ledger', 'Operation', 'Owner', 'Projection']

_ID = re.compile('[0-9a-f]{32}')
_LABEL = re.compile('[a-zA-Z0-9_.:-]{1,128}')


@dataclass(frozen=True)
class Owner:
    profile: str
    issue_url: str
    run_id: str
    task_name: str
    claim_id: str
    binding_id: str
    binding_epoch: int

    def __post_init__(self) -> None:
        if not valid_name(self.profile) or not _ID.fullmatch(self.run_id):
            raise ValueError('Missing Profile or Run identity')
        if type(self.binding_epoch) is not int or self.binding_epoch <= 0:
            raise ValueError('Missing binding generation')
        if not all(_LABEL.fullmatch(k) and k != 'unknown' for k in (self.task_name, self.claim_id, self.binding_id)):
            raise ValueError('Incomplete Task owner')
        _validate_link(self.issue_url)


def _validate_link(link: str) -> None:
    url = urlsplit(link)
    if (url.scheme != 'https' or not url.hostname or url.username is not None or url.query or url.fragment
            or not re.fullmatch(r'https://[A-Za-z0-9.:-]+(?:/[A-Za-z0-9_-]+)*/issues/[A-Za-z0-9_-]+', link)):
        raise ValueError('Expected a public Multica issue link without credentials or query')


@dataclass(frozen=True)
class Operation:
    owner: Owner
    operation_id: str
    delivery_id: str
    start_digest: str

    def __post_init__(self) -> None:
        ids = (self.operation_id, self.delivery_id)
        if not isinstance(self.owner, Owner) or not all(_ID.fullmatch(k) for k in ids):
            raise ValueError('Expected an owner and stable operation and delivery IDs')


@dataclass(frozen=True)
class Projection:
    operation_id: str
    delivery_id: str
    owner: Owner
    run_path: str
    state: str
    events: tuple[str, ...]
    updated_at: float


# No retry transition from OUTCOME_UNKNOWN, including after restart. An
# authoritative receipt may race the local submit result or arrive much later.
_NEXT = {
    'WAITING': {'READY', 'FENCED'},
    'READY': {'OUTCOME_UNKNOWN', 'FENCED', 'ADMITTED', 'REJECTED', 'CONSUMED'},
    'OUTCOME_UNKNOWN': {'ADMITTED', 'REJECTED', 'CONSUMED', 'FENCED'},
    'ADMITTED': {'REJECTED', 'CONSUMED', 'FENCED'},
}


class Ledger:
    def __init__(self, root: Path) -> None:
        self.db = Database.for_profile(root)
        with self.db.connect() as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('''CREATE TABLE IF NOT EXISTS gateway_operations (
                operation_id TEXT PRIMARY KEY NOT NULL, delivery_id TEXT NOT NULL UNIQUE,
                owner TEXT NOT NULL, start_digest TEXT NOT NULL, state TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS gateway_events (
                seq INTEGER PRIMARY KEY, operation_id TEXT NOT NULL REFERENCES gateway_operations(operation_id),
                kind TEXT NOT NULL, recorded_at REAL NOT NULL, UNIQUE (operation_id, kind))''')

    def register(self, op: Operation) -> None:
        owner = json.dumps(asdict(op.owner), sort_keys=True)
        with self.db.connect() as db, db:
            db.execute('BEGIN IMMEDIATE')
            inserted = db.execute('INSERT OR IGNORE INTO gateway_operations VALUES (?, ?, ?, ?, ?)',
                                  (op.operation_id, op.delivery_id, owner, op.start_digest, 'WAITING'))
            if inserted.rowcount:
                db.execute('INSERT INTO gateway_events(operation_id,kind,recorded_at) VALUES (?,?,?)',
                           (op.operation_id, 'WAITING', time()))
            else:
                row = db.execute('SELECT delivery_id,owner,start_digest FROM gateway_operations WHERE operation_id=?',
                                 (op.operation_id,)).fetchone()
                if row != (op.delivery_id, owner, op.start_digest):
                    raise ValueError('Operation identity conflict')

    @staticmethod
    def _read(db, key: str) -> tuple[Operation, str]:
        row = db.execute('SELECT owner,delivery_id,start_digest,state FROM gateway_operations WHERE operation_id=?',
                         (key,)).fetchone()
        if not row:
            raise KeyError(key)
        return Operation(Owner(**json.loads(row[0])), key, row[1], row[2]), row[3]

    def read(self, key: str) -> tuple[Operation, str]:
        with self.db.connect() as db:
            return self._read(db, key)

    def advance(self, key: str, kind: str) -> bool:
        with self.db.connect() as db, db:
            db.execute('BEGIN IMMEDIATE')
            _, state = self._read(db, key)
            if kind not in _NEXT.get(state, set()):
                return False
            db.execute('UPDATE gateway_operations SET state=? WHERE operation_id=?', (kind, key))
            event = 'SUBMIT_INTENT' if kind == 'OUTCOME_UNKNOWN' else kind
            db.execute('INSERT INTO gateway_events(operation_id,kind,recorded_at) VALUES (?,?,?)', (key, event, time()))
            return True

    def pending(self) -> tuple[str, ...]:
        with self.db.connect() as db:
            rows = db.execute("SELECT operation_id FROM gateway_operations "
                              "WHERE state IN ('WAITING','READY','OUTCOME_UNKNOWN','ADMITTED') ORDER BY rowid")
            return tuple(row[0] for row in rows)

    def project(self, key: str) -> Projection:
        with self.db.connect() as db, db:
            db.execute('BEGIN')
            op, state = self._read(db, key)
            events = db.execute('SELECT kind,recorded_at FROM gateway_events WHERE operation_id=? ORDER BY seq',
                                (key,)).fetchall()
        path = f'/p/{op.owner.profile}/runs/{op.owner.run_id}'
        return Projection(key, op.delivery_id, op.owner, path, state, tuple(e[0] for e in events), events[-1][1])
