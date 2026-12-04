"""Connection policy and transactional migrations for the Profile database."""

import re
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

BUSY_TIMEOUT_MS = 5000
MIGRATIONS = Path(__file__).with_name('migrations')
_NAME = re.compile(r'([0-9]{4})_[a-z][a-z0-9_]*\.sql')


def numbered_migrations(directory):
    scripts = {}
    for path in sorted(directory.glob('*.sql')):
        match = _NAME.fullmatch(path.name)
        if not match:
            raise ValueError(f'Invalid migration filename: {path.name}')
        version = int(match[1])
        if version in scripts:
            raise ValueError(f'Duplicate migration number: {version}')
        scripts[version] = path
    if not scripts or sorted(scripts) != list(range(1, len(scripts) + 1)):
        raise ValueError('Migrations must be consecutive and start at 0001')
    return [scripts[number] for number in range(1, len(scripts) + 1)]


def _statements(script):
    # complete_statement handles semicolons in strings and trigger bodies.
    pending = ''
    for char in script:
        pending += char
        if char == ';' and sqlite3.complete_statement(pending):
            yield pending
            pending = ''
    if pending.strip():
        # Permit trailing SQL comments, but reject a missing terminator.
        remainder = re.sub(r'/\*.*?\*/|--[^\n]*', '', pending, flags=re.S)
        if remainder.strip():
            raise ValueError('Incomplete SQL migration statement')


def _migration_authorizer(action, _arg1, _arg2, _db, _trigger):
    if action in (sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT,
                  sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH, sqlite3.SQLITE_PRAGMA):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


class Database:
    def __init__(self, path, *, migrations=MIGRATIONS):
        self.path = Path(path).expanduser().resolve()
        self._migrations = migrations

    @classmethod
    def for_profile(cls, profile_root):
        return cls(Path(profile_root) / 'evolis' / 'storage.sqlite3')

    @contextmanager
    def connect(self):
        """Open a caller-owned connection in autocommit mode; close on exit."""
        scripts = numbered_migrations(self._migrations)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, isolation_level=None,
                                     timeout=BUSY_TIMEOUT_MS / 1000)) as conn:
            conn.execute('PRAGMA foreign_keys = ON')
            conn.execute('PRAGMA recursive_triggers = ON')
            self._enable_wal(conn)
            self._upgrade(conn, scripts)
            yield conn

    @staticmethod
    def _enable_wal(conn):
        deadline = time.monotonic() + BUSY_TIMEOUT_MS / 1000
        while True:
            try:
                if conn.execute('PRAGMA journal_mode').fetchone()[0] == 'wal':
                    return
                if conn.execute('PRAGMA journal_mode = WAL').fetchone()[0] == 'wal':
                    return
                raise sqlite3.OperationalError('Could not enable SQLite WAL')
            except sqlite3.OperationalError as exc:
                # Switching journal modes can return BUSY without invoking the
                # normal busy handler when multiple processes open a fresh DB.
                if str(exc) != 'database is locked' or time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)

    @staticmethod
    def _upgrade(conn, scripts):
        version = conn.execute('PRAGMA user_version').fetchone()[0]
        if version == len(scripts):
            return
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            version = conn.execute('PRAGMA user_version').fetchone()[0]
            if not 0 <= version <= len(scripts):
                raise ValueError(f'Unsupported database schema version: {version}')
            if version == len(scripts):
                return
            restricting = True

            def authorize(*args):
                return _migration_authorizer(*args) if restricting else sqlite3.SQLITE_OK

            # Python 3.10 cannot reliably uninstall an authorizer with None.
            conn.set_authorizer(authorize)
            try:
                for path in scripts[version:]:
                    for statement in _statements(path.read_text(encoding='utf-8')):
                        conn.execute(statement)
            finally:
                restricting = False
            # PRAGMA assignment cannot bind parameters; this value is an integer
            # derived solely from the number of validated bundled migrations.
            conn.execute(f'PRAGMA user_version = {len(scripts)}')
