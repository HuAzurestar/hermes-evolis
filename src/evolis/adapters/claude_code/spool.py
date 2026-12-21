"""Bounded best-effort spool; only validated observations may enter it."""

import os
import sqlite3
import stat
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from evolis.contracts.rpc import (
    HookDecision,
    HookEventRequest,
    ProtocolError,
    decode_request,
    encode_frame,
)

__all__ = ['ObservationSpool']


def _public_observation(event: HookEventRequest) -> bool:
    params = event.params
    return (params.observe_only and params.run_id is None
            and params.capability is None and params.route is None)


class ObservationSpool:
    def __init__(self, directory: Path):
        self.directory = directory

    @contextmanager
    def _database(self) -> Iterator[sqlite3.Connection]:
        if not hasattr(os, 'getuid'):
            raise OSError
        self.directory.mkdir(mode=0o700, exist_ok=True)
        info = self.directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise OSError
        path = self.directory / 'observations.sqlite3'
        if path.is_symlink():
            raise OSError
        with closing(sqlite3.connect(path, timeout=0)) as database, database:
            database.execute('CREATE TABLE IF NOT EXISTS observations (id INTEGER PRIMARY KEY, frame BLOB UNIQUE)')
            database.execute('BEGIN IMMEDIATE')
            yield database

    def save(self, event: HookEventRequest) -> None:
        if not _public_observation(event):
            raise ValueError('Only observations may be spooled.')
        with self._database() as database:
            database.execute('INSERT OR IGNORE INTO observations (frame) VALUES (?)', (encode_frame(event),))
            database.execute('DELETE FROM observations WHERE id IN '
                             '(SELECT id FROM observations ORDER BY id DESC LIMIT -1 OFFSET 128)')

    def replay_one(self, send: Callable[[HookEventRequest], HookDecision]) -> None:
        with self._database() as database:
            row = database.execute('SELECT id, frame FROM observations ORDER BY id LIMIT 1').fetchone()
            if row is None:
                return
            try:
                event = decode_request(row[1])
            except ProtocolError:
                event = None
            # Claim once and commit before network I/O. A lost reply cannot
            # safely distinguish a dropped request from a completed operation.
            database.execute('DELETE FROM observations WHERE id = ?', (row[0],))
        if isinstance(event, HookEventRequest) and _public_observation(event):
            send(event)
