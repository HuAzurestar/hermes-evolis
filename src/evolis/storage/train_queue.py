"""Revisioned train queue storage, separate from engine Run snapshots."""

import sqlite3
from contextlib import closing

from .database import Database
from .state import append_audit, load_run

__all__ = ['QueueChanged', 'QueueStorage']


class QueueChanged(RuntimeError):
    """The operator was looking at a superseded queue revision."""


class QueueStorage:
    def __init__(self, database: Database, target: str) -> None:
        if target not in {'develop', 'main'}:
            raise ValueError('Invalid train target')
        self.database = database
        self.target = target

    def read(self) -> tuple[int, str] | None:
        """Never create or migrate a Profile database from a read."""
        path = self.database.path
        if not path.is_file():
            return None
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as conn:
            conn.execute('BEGIN')
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'train_queue'"
            ).fetchone():
                return None
            row = conn.execute('SELECT revision, state_json FROM train_queue WHERE target = ?', (self.target,))
            return row.fetchone()

    def write(self, expected: int, state: str, event: str, *, proof: dict[str, str | int] | None = None) -> int:
        with self.database.connect() as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT revision FROM train_queue WHERE target = ?', (self.target,)).fetchone()
            current = row[0] if row else 0
            if current != expected:
                raise QueueChanged('Train queue changed; reload and confirm the new revision')
            if event in {'resume', 'background_eject', 'complete', 'external_landing'}:
                dispatch = load_run(conn, 'train-dispatch:' + self.target)
                if dispatch and event == 'resume' and dispatch['phase'] == 'post_smoke_failed':
                    raise QueueChanged('Review the failed landing before resuming this train')
                if dispatch and event != 'resume' and dispatch['phase'] not in {'completed', 'released'}:
                    raise QueueChanged('A reserved dispatch takes precedence over queue reconciliation or admission')
            revision = current + 1
            conn.execute(
                'INSERT INTO train_queue (target, revision, state_json) VALUES (?, ?, ?) '
                'ON CONFLICT(target) DO UPDATE SET revision = excluded.revision, state_json = excluded.state_json',
                (self.target, revision, state),
            )
            append_audit(conn, 'merge_train.queue_changed', actor='merge-train', details={
                'operation': event, 'target': self.target, 'revision': revision,
                **({'proof': proof} if proof is not None else {}),
            })
        return revision
