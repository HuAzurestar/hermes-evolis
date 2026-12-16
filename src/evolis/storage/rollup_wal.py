"""Publish a fresh rollup index only after SQLite has switched it to WAL."""
import os
import sqlite3
from contextlib import closing, contextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory

__all__ = ['rollup_writer']


@contextmanager
def rollup_writer(path: Path):
    if not path.exists():
        _publish_empty_index(path)
    with closing(sqlite3.connect(path, timeout=0.25)) as db:
        if db.execute('PRAGMA journal_mode').fetchone()[0] != 'wal':
            _enable_wal(db)  # Upgrade an existing legacy index in place.
        yield db


def _enable_wal(db: sqlite3.Connection) -> None:
    if db.execute('PRAGMA journal_mode=WAL').fetchone()[0] != 'wal':
        raise sqlite3.OperationalError('Could not enable WAL for the rollup index')


def _publish_empty_index(path: Path) -> None:
    # The journal-mode change can block even a sqlite_master read. Keep the
    # new file private until the pragma finishes and the connection closes.
    with TemporaryDirectory(dir=path.parent) as folder:
        seed = Path(folder) / path.name
        with closing(sqlite3.connect(seed, timeout=0.25)) as db:
            _enable_wal(db)
        # A concurrent creator may already be serving readers. Never replace it.
        with suppress(FileExistsError):
            os.link(seed, path)
