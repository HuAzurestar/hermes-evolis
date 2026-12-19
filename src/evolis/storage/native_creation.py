"""Connection-scoped native identity reservations, not Run creation or execution grants.

The caller owns the schema, the authenticated inputs and BEGIN IMMEDIATE. Results
are provisional until the outer transaction commits. No database is opened here.
"""

import re
import sqlite3
from contextlib import contextmanager
from dataclasses import astuple, dataclass
from uuid import uuid4

from evolis.storage.state import append_audit

__all__ = ['Allocation', 'AllocationConflict', 'AllocationRequest', 'allocate', 'begin_attempt', 'lookup',
           'matches', 'revoke']

_MAX_INTEGER = (1 << 63) - 1


class AllocationConflict(RuntimeError):
    """An existing identity, stale revision or revocation precludes this write."""


def _identifier(value):
    if not isinstance(value, str) or not re.fullmatch('[0-9a-f]{32}', value):
        raise ValueError('invalid_identifier')
    return value


def _number(value, minimum):
    if type(value) is not int or not minimum <= value <= _MAX_INTEGER:
        raise ValueError('invalid_counter')
    return value


@dataclass(frozen=True)
class AllocationRequest:
    """Pinned development start. Workspace digest covers repository and planned root, not the future Git dir."""

    operation_id: str
    node_id: str
    generation: int
    profile_digest: str
    actor_digest: str
    session_id: str
    scope_digest: str
    definition_digest: str
    execution_digest: str
    workspace_digest: str
    base_sha: str

    def __post_init__(self):
        _identifier(self.operation_id)
        _identifier(self.node_id)
        _number(self.generation, 1)
        if not isinstance(self.session_id, str) or not self.session_id.strip():
            raise ValueError('invalid_session')
        if not isinstance(self.base_sha, str) or not re.fullmatch('[0-9a-f]{40}(?:[0-9a-f]{24})?', self.base_sha):
            raise ValueError('invalid_base')
        for value in (self.profile_digest, self.actor_digest, self.scope_digest, self.definition_digest,
                      self.execution_digest, self.workspace_digest):
            if not isinstance(value, str) or not re.fullmatch('[0-9a-f]{64}', value):
                raise ValueError('invalid_digest')


@dataclass(frozen=True)
class Allocation:
    request: AllocationRequest
    run_id: str
    initial_binding_id: str
    revision: int
    attempt_id: str | None
    revoked: bool


def _decode(row) -> Allocation:
    *fields, run_id, binding_id, revision, attempt, revoked = row
    if attempt is not None:
        _identifier(attempt)
    if type(revoked) is not int or revoked not in (0, 1) or _number(revision, 0) != int(attempt is not None) + revoked:
        raise AllocationConflict('invalid_allocation_state')
    return Allocation(AllocationRequest(*fields), _identifier(run_id), _identifier(binding_id),
                      revision, attempt, bool(revoked))


def lookup(conn, operation_id: str) -> Allocation | None:
    """Return the original reservation, including any revocation, without initiating work."""
    row = conn.execute(
        'SELECT operation_id, node_id, generation, profile_digest, actor_digest, session_id, scope_digest, '
        'definition_digest, execution_digest, workspace_digest, base_sha, run_id, initial_binding_id, '
        'revision, attempt_id, revoked FROM main.native_start_allocations WHERE operation_id = ?',
        (_identifier(operation_id),),
    ).fetchone()
    return None if row is None else _decode(row)


def matches(conn, operation_id: str, node_id: str, generation: int, run_id: str) -> tuple[Allocation, ...]:
    """Union, not intersection. Surface competing and revoked rows, never an issuance receipt."""
    rows = conn.execute(
        'SELECT operation_id, node_id, generation, profile_digest, actor_digest, session_id, scope_digest, '
        'definition_digest, execution_digest, workspace_digest, base_sha, run_id, initial_binding_id, '
        'revision, attempt_id, revoked FROM main.native_start_allocations '
        'WHERE operation_id = ? OR (node_id = ? AND generation = ?) OR run_id = ? ORDER BY operation_id',
        (_identifier(operation_id), _identifier(node_id), _number(generation, 1), _identifier(run_id)),
    )
    return tuple(_decode(row) for row in rows)


@contextmanager
def _atomic(conn):
    if not conn.in_transaction:
        raise ValueError('transaction_required')
    conn.execute('SAVEPOINT native_allocation')
    try:
        yield
    except BaseException:
        if conn.in_transaction:
            conn.execute('ROLLBACK TO native_allocation')
            conn.execute('RELEASE native_allocation')
        raise
    conn.execute('RELEASE native_allocation')


def _record(conn, request, action) -> Allocation:
    current = lookup(conn, request.operation_id)
    if current is None or current.request != request:
        raise AllocationConflict('allocation_changed')
    append_audit(conn, 'native_start.' + action, actor=request.actor_digest, run_id=current.run_id,
                 details={'operation_id': request.operation_id, 'revision': current.revision})
    return current


def allocate(conn, request: AllocationRequest) -> tuple[Allocation, bool]:
    """Only a new row gets fresh IDs; a replay never refreshes a revoked or started reservation."""
    if type(request) is not AllocationRequest:
        raise ValueError('invalid_request')
    with _atomic(conn):
        saved = lookup(conn, request.operation_id)
        if saved is not None:
            if saved.request != request:
                raise AllocationConflict('operation_conflict')
            return saved, False
        if conn.execute('SELECT 1 FROM main.native_start_allocations WHERE profile_digest <> ? LIMIT 1',
                        (request.profile_digest,)).fetchone():
            raise AllocationConflict('profile_conflict')
        try:
            inserted = conn.execute(
                'INSERT INTO main.native_start_allocations '
                '(operation_id, node_id, generation, profile_digest, actor_digest, session_id, scope_digest, '
                'definition_digest, execution_digest, workspace_digest, base_sha, run_id, initial_binding_id, '
                'revision, attempt_id, revoked) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, 0)',
                (*astuple(request), _identifier(uuid4().hex), _identifier(uuid4().hex)),
            )
        except sqlite3.IntegrityError as exc:
            raise AllocationConflict('identity_conflict') from exc
        if inserted.rowcount != 1:
            raise AllocationConflict('allocation_changed')
        return _record(conn, request, 'allocated'), True


def _expected(conn, previous: Allocation):
    _number(previous.revision, 0)
    if type(previous.revoked) is not bool or lookup(conn, previous.request.operation_id) != previous:
        raise AllocationConflict('stale_allocation')


def begin_attempt(conn, previous: Allocation) -> Allocation:
    """Claim the sole attempt. Never interpret this marker as a published Run."""
    with _atomic(conn):
        _expected(conn, previous)
        cursor = conn.execute(
            'UPDATE main.native_start_allocations SET revision = revision + 1, attempt_id = ? '
            'WHERE operation_id = ? AND revision = ? AND revoked = 0 AND attempt_id IS NULL',
            (_identifier(uuid4().hex), previous.request.operation_id, previous.revision),
        )
        if cursor.rowcount != 1:
            raise AllocationConflict('attempt_unavailable')
        return _record(conn, previous.request, 'attempted')


def revoke(conn, previous: Allocation) -> Allocation:
    """Fence further attempts without freeing any identity or losing an uncertain attempt."""
    with _atomic(conn):
        _expected(conn, previous)
        if previous.revoked:
            return previous
        cursor = conn.execute(
            'UPDATE main.native_start_allocations SET revision = revision + 1, revoked = 1 '
            'WHERE operation_id = ? AND revision = ? AND revoked = 0',
            (previous.request.operation_id, previous.revision),
        )
        if cursor.rowcount != 1:
            raise AllocationConflict('stale_allocation')
        return _record(conn, previous.request, 'revoked')
