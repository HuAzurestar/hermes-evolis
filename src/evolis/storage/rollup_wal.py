"""Stage the Dashboard's first WAL transition before publishing the index."""
import os
import sqlite3
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory

__all__ = ['ensure_wal', 'writer_folders']


def writer_folders(target: Path, name: str) -> Iterator[tuple[Path, bool]]:
    """Yield a private seed directory if needed, then the live directory.

    The writer closes each connection before advancing. Even sqlite_master
    reads can block while SQLite is switching an empty database to WAL.
    """
    if not target.is_dir():
        return
    path = target / name
    if not path.exists():
        with TemporaryDirectory(dir=target) as folder:
            seed = Path(folder)
            yield seed, True
            # Never replace another creator's database or detach its sidecars.
            with suppress(FileExistsError):
                os.link(seed / name, path)
    yield target, False


def ensure_wal(db: sqlite3.Connection) -> None:
    if db.execute('PRAGMA journal_mode').fetchone()[0] == 'wal':
        return
    if db.execute('PRAGMA journal_mode=WAL').fetchone()[0] != 'wal':
        raise sqlite3.OperationalError('Could not enable WAL for the rollup index')
