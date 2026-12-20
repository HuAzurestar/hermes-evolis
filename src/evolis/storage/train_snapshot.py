"""Fail-closed checks for train exports. Use only inside the caller's pinned read transaction."""

import json
import sqlite3

__all__ = ['SUPPORTED_VERSIONS', 'inspect_version']

_LEGACY = 3
_ALLOCATIONS = 4
SUPPORTED_VERSIONS = frozenset({_LEGACY, _ALLOCATIONS})
_TABLE = 'native_start_allocations'
_KEYS = {('operation_id',), ('node_id', 'generation'), ('run_id',), ('initial_binding_id',), ('attempt_id',)}

# Deliberately narrow: accept the rehearsed layout, not arbitrary DDL with the same version.
# SQLite index metadata alone cannot attest the CHECK clauses. Never execute this text.
_LAYOUT = """
    operation_id TEXT PRIMARY KEY NOT NULL,
    node_id TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK(typeof(generation) = 'integer' AND generation > 0),
    profile_digest TEXT NOT NULL,
    actor_digest TEXT NOT NULL,
    session_id TEXT NOT NULL,
    scope_digest TEXT NOT NULL,
    definition_digest TEXT NOT NULL,
    execution_digest TEXT NOT NULL,
    workspace_digest TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    run_id TEXT UNIQUE NOT NULL,
    initial_binding_id TEXT UNIQUE NOT NULL,
    revision INTEGER NOT NULL CHECK(revision >= 0),
    attempt_id TEXT UNIQUE,
    revoked INTEGER NOT NULL CHECK(revoked IN (0, 1)),
    UNIQUE(node_id, generation)
)
"""


def _check_allocations(conn):
    indexes = conn.execute('SELECT name FROM pragma_index_list(?, ?) WHERE "unique" = 1 AND partial = 0',
                           (_TABLE, 'main')).fetchall()
    keys = {tuple(row[0] for row in conn.execute(
        'SELECT name FROM pragma_index_info(?, ?) ORDER BY seqno', (index, 'main'))) for (index,) in indexes}
    sql, = conn.execute('SELECT sql FROM main.sqlite_schema WHERE type = ? AND name = ?', ('table', _TABLE)).fetchone()
    if not _KEYS.issubset(keys) or sql.partition('(')[2].split() != _LAYOUT.split():
        raise ValueError('invalid_allocation_schema')
    # Even a revoked attempt lacks a terminal creation reconciliation in this format.
    if conn.execute('SELECT 1 FROM main.native_start_allocations LIMIT 1').fetchone():
        raise ValueError('allocation_reconciliation_required')


def _check_tables(conn, version):
    tables = {name for (name,) in conn.execute(
        "SELECT name FROM main.sqlite_schema WHERE type = 'table' AND rootpage > 0")}
    if not {'train_queue', 'run_state', 'audit_events'}.issubset(tables):
        raise ValueError('incomplete_train_schema')
    native = {row[0] for row in conn.execute(
        "SELECT lower(name) FROM main.sqlite_schema WHERE type IN ('table','view') "
        "AND lower(name) GLOB 'native_start*'")}
    if version == _LEGACY:
        if native:
            raise ValueError('unexpected_allocation_schema')
    elif native != {_TABLE} or _TABLE not in tables:
        raise ValueError('invalid_allocation_schema')
    else:
        _check_allocations(conn)
    return tables


def _check_starts(conn):
    # Include orphan slots, reverse links and unknown start record kinds on both schema versions.
    if conn.execute("SELECT 1 FROM main.run_state WHERE lower(run_id) GLOB 'train-start*' LIMIT 1").fetchone():
        raise ValueError('start_reconciliation_required')
    if conn.execute("SELECT 1 FROM main.audit_events WHERE event_type GLOB 'native_start.*' "
                    "OR event_type = 'merge_train.start_recorded' LIMIT 1").fetchone():
        raise ValueError('start_reconciliation_required')


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError('duplicate_snapshot_key')
    return result


def _check_embedded(conn, target):
    # A backup may include the synthetic journal. Never ignore an unresolved operation in it.
    if conn.execute('SELECT 1 FROM main.train_migration_journal WHERE target = ? AND complete IS NOT 1 LIMIT 1',
                    (target,)).fetchone():
        raise ValueError('incomplete_journal')
    rows = conn.execute('SELECT pending, outcome_json FROM main.train_migration_operations WHERE target = ?', (target,))
    for pending, payload in rows:
        if type(pending) is not int or pending != 0 or not isinstance(payload, str):
            raise ValueError('pending_write')
        outcome = json.loads(payload, object_pairs_hook=_unique)
        if not isinstance(outcome, dict) or outcome.get('status') not in ('confirmed', 'not_written'):
            raise ValueError('pending_write')


def inspect_version(conn: sqlite3.Connection, target: str, *, expected: int | None = None) -> int:
    """Validate the same committed generation as the subsequent queue and journal reads."""
    if not conn.in_transaction:
        raise ValueError('snapshot_transaction_required')
    version = conn.execute('PRAGMA main.user_version').fetchone()[0]
    if version not in SUPPORTED_VERSIONS:
        raise ValueError('unsupported_source_schema')
    if expected is not None and version != expected:
        raise ValueError('snapshot_changed')
    tables = _check_tables(conn, version)
    _check_starts(conn)
    journal = {'train_migration_journal', 'train_migration_operations'}
    if (expected is None or journal & tables) and not journal.issubset(tables):
        raise ValueError('incomplete_migration_journal')
    if expected is not None and journal.issubset(tables):
        _check_embedded(conn, target)
    return version
