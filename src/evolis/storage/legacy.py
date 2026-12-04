"""Explicit import of committed legacy Run JSON snapshots into SQLite."""

from pathlib import Path

from ..core.run_store import RunStore
from .database import Database
from .state import save_run


def import_legacy_runs(profile_root: str | Path, database: Database) -> int:
    """Import missing or newer Runs atomically, without modifying the source."""
    store = RunStore(profile_root)
    with database.connect() as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        return sum(save_run(conn, snapshot) for snapshot in store.list_runs())
