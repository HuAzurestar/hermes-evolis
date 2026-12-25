"""Durably fence duplicate native commands before entering business code."""

import json
import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path

__all__ = ['IngressFence']


class IngressFence:
    """Persist only opaque identities, not host input, credentials or results.

    A committed reservation followed by disconnect is deliberately ambiguous.
    A caller must query the authoritative Run instead of replaying a write.
    """

    def __init__(self, root: Path):
        self.path = root / 'evolis' / 'daemon' / 'ingress.sqlite3'

    def reserve(self, identity: tuple) -> bool:
        key = sha256(json.dumps(identity, separators=(',', ':')).encode()).hexdigest()
        with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS ingress (identity TEXT PRIMARY KEY) WITHOUT ROWID')
            return db.execute('INSERT OR IGNORE INTO ingress VALUES (?)', (key,)).rowcount == 1

    def refused(self, identity: tuple) -> None:
        """Only a definitive refusal permits another transport to attempt delivery."""
        key = sha256(json.dumps(identity, separators=(',', ':')).encode()).hexdigest()
        with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
            db.execute('DELETE FROM ingress WHERE identity=?', (key,))
