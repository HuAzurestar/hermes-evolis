"""Connection policy and transactional migrations for the Profile database."""

import re
import sqlite3
import time
from contextlib import closing, contextmanager
from functools import cache
from pathlib import Path

__all__ = ['BUSY_TIMEOUT_MS', 'MIGRATIONS', 'Database', 'numbered_migrations']

BUSY_TIMEOUT_MS = 5000
_FLEET_VERSION = 4
_FLEET_SCRIPT = '0004_train_fleet.sql'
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


@cache
def _fleet_ddl() -> frozenset[str]:
    # sqlite_schema retains the static CREATE statements without leading
    # comments or trailing semicolons. Check constraints and triggers too.
    script = (MIGRATIONS / _FLEET_SCRIPT).read_text(encoding='utf-8')
    statements = _statements(re.sub(r'^--[^\n]*', '', script, flags=re.M))
    return frozenset(s.strip()[:-1] for s in statements if s.lstrip().startswith('CREATE '))


def _check_fleet(conn, scripts, version):
    # A private allocation-only rehearsal also used user_version 4. It must
    # neither satisfy the production fast path nor be accepted by a later upgrade.
    if version != _FLEET_VERSION or len(scripts) < version or scripts[version - 1].name != _FLEET_SCRIPT:
        return
    schema = dict(conn.execute(
        "SELECT name, sql FROM main.sqlite_schema WHERE type IN ('table', 'view', 'trigger') "
        "AND (name GLOB 'train_*' OR lower(name) GLOB 'native_start*' OR name IN ('run_state', 'audit_events'))"))
    if (any(name.lower().startswith('native_start') for name in schema)
            or not {'train_queue', 'run_state', 'audit_events'}.issubset(schema)
            or not _fleet_ddl().issubset(schema.values())):
        raise ValueError('Incompatible train fleet schema: 4')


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
            version = conn.execute('PRAGMA user_version').fetchone()[0]
            _check_fleet(conn, scripts, version)
            self._enable_wal(conn)
            if version != len(scripts):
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
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            version = conn.execute('PRAGMA user_version').fetchone()[0]
            _check_fleet(conn, scripts, version)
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
            _check_fleet(conn, scripts, len(scripts))
            # PRAGMA assignment cannot bind parameters; this value is an integer
            # derived solely from the number of validated bundled migrations.
            conn.execute(f'PRAGMA user_version = {len(scripts)}')
