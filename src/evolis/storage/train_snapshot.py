"""Fail-closed checks for train exports. Use only inside the caller's pinned read transaction."""

import json
import re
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


_JOURNAL = {'train_migration_journal', 'train_migration_operations'}
_KEY = re.compile(r'[a-zA-Z0-9_.:-]{1,128}')
_DIGEST = re.compile(r'[a-f0-9]{64}')
_SHA = re.compile(r'[a-f0-9]{40}')


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _source(row):
    return (isinstance(row, dict) and row.keys() == {'run_id', 'head', 'tag'}
            and _matches(_KEY, row['run_id']) and _matches(_SHA, row['head']) and _matches(_KEY, row['tag']))


def _landing(row):
    return (isinstance(row, dict) and row.keys() == {'delivery', 'landing_sha', 'promotion_run_id'}
            and _source(row['delivery']) and _matches(_SHA, row['landing_sha'])
            and (row['promotion_run_id'] is None or _matches(_KEY, row['promotion_run_id'])))


def _decode(payload):
    if not isinstance(payload, str):
        raise ValueError('invalid_journal_payload')
    return json.loads(payload, object_pairs_hook=_unique)


def _count(value):
    return type(value) is int and value >= 0


def _embedded_count(conn, target):
    rows = conn.execute('SELECT source_id, repository, snapshot_sha256, journal_revision, operation_count, '
                        'complete, deliveries_json, landings_json FROM main.train_migration_journal '
                        'WHERE target COLLATE BINARY = ?', (target,)).fetchmany(2)
    if len(rows) != 1:
        raise ValueError('journal_header_required')
    source, repo, checksum, revision, count, complete, deliveries, landings = rows[0]
    if type(complete) is not int or complete != 1:
        raise ValueError('incomplete_journal')
    if (not _matches(_KEY, source) or repo != 'HuAzurestar/hermes-evolis' or not _matches(_DIGEST, checksum)
            or not _count(revision) or not _count(count)):
        raise ValueError('invalid_journal_header')
    for payload, valid in ((deliveries, _source), (landings, _landing)):
        records = _decode(payload)
        if not isinstance(records, list) or not all(valid(row) for row in records):
            raise ValueError('invalid_journal_payload')
    return count


def _check_intent(key, intent):
    fields = {'operation_id', 'kind', 'attempt', 'base_sha', 'head_sha', 'members'}
    if not isinstance(intent, dict) or intent.keys() != fields or intent['operation_id'] != key:
        raise ValueError('journal_operation_mismatch')
    if (intent['kind'] not in ('publish', 'draft', 'ready', 'merge', 'tag', 'revert')
            or not _count(intent['attempt']) or not intent['attempt']
            or not _matches(_SHA, intent['base_sha']) or not _matches(_SHA, intent['head_sha'])):
        raise ValueError('invalid_journal_payload')
    members = intent['members']
    if not isinstance(members, list) or not members or not all(_source(row) for row in members):
        raise ValueError('invalid_journal_payload')


def _check_outcome(key, outcome):
    if not isinstance(outcome, dict) or outcome.get('status') not in ('confirmed', 'not_written'):
        raise ValueError('pending_write')
    fields = {'operation_id', 'intent_digest', 'status', 'result_sha'}
    if outcome.keys() != fields or outcome['operation_id'] != key:
        raise ValueError('journal_operation_mismatch')
    if not _matches(_DIGEST, outcome['intent_digest']):
        raise ValueError('invalid_journal_payload')
    result = outcome['result_sha']
    if not (_matches(_SHA, result) if outcome['status'] == 'confirmed' else result is None):
        raise ValueError('invalid_journal_payload')


def _check_embedded(conn, target):
    # Check structural coverage only. The original manifest and receipts still need independent reconciliation.
    owners = [row[0] for row in conn.execute('SELECT target FROM main.train_migration_journal LIMIT 3')]
    if any(owner not in ('develop', 'main') for owner in owners) or len(set(owners)) != len(owners):
        raise ValueError('journal_header_required')
    targets = conn.execute('SELECT DISTINCT target COLLATE BINARY FROM main.train_migration_operations')
    if any(owner not in owners for (owner,) in targets):
        raise ValueError('journal_header_required')
    expected = _embedded_count(conn, target)
    seen = set()
    rows = conn.execute('SELECT operation_id, pending, intent_json, outcome_json '
                        'FROM main.train_migration_operations WHERE target COLLATE BINARY = ?', (target,))
    for key, pending, request, response in rows:
        if type(pending) is not int or pending != 0 or not isinstance(response, str):
            raise ValueError('pending_write')
        if not _matches(_KEY, key) or key in seen:
            raise ValueError('journal_operation_mismatch')
        _check_intent(key, _decode(request))
        _check_outcome(key, _decode(response))
        seen.add(key)
    if len(seen) != expected:
        raise ValueError('journal_coverage_mismatch')


def _check_backup(conn, target, tables):
    objects = {row[0] for row in conn.execute(
        "SELECT name FROM main.sqlite_schema WHERE type IN ('table','view') AND lower(name) GLOB 'train_migration_*'")}
    if not objects:
        return  # Legacy backup without journal tables.
    if objects != _JOURNAL or not _JOURNAL.issubset(tables):
        raise ValueError('incomplete_migration_journal')
    try:
        _check_embedded(conn, target)
    except sqlite3.DatabaseError as exc:
        raise ValueError('incomplete_migration_journal') from exc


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
    if expected is not None:
        _check_backup(conn, target, tables)
    elif not _JOURNAL.issubset(tables):
        raise ValueError('incomplete_migration_journal')
    return version
