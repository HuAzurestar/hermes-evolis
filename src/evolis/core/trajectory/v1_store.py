"""SQLite adapter for the v1 trajectory port, independent of the legacy JSONL recorder."""

from collections.abc import Generator
from contextlib import closing
from pathlib import Path
from sqlite3 import Connection, IntegrityError
from typing import Protocol

from evolis.ports.trajectory import RunHeader, TrajectoryEvent, TrajectoryStore
from evolis.storage.blobs import BlobStore
from evolis.storage.database import Database

__all__ = ['SQLiteTrajectoryStore']

_NO_PAYLOAD = frozenset({'secret_used', 'host_approval_event', 'human_decision'})


class _BlobAccess(Protocol):
    def put(self, conn: Connection, payload: bytes) -> str: ...
    def get(self, sha: str) -> bytes: ...


def _header_row(conn: Connection, run_id: str) -> tuple[str, str | None] | None:
    return conn.execute(
        'SELECT header_json, requirement_snapshot_sha FROM trajectory_run_headers WHERE run_id = ?',
        (run_id,),
    ).fetchone()


class SQLiteTrajectoryStore(TrajectoryStore):
    """Use the Profile database and BlobStore without enabling recording or migration of legacy logs.

    Optional snapshots and payloads are opaque, caller-sanitized bytes. Only their
    SHA-256 references are stored in SQLite; normal port reads do not load blobs.
    The store does not redact arbitrary data. Never pass credentials, raw prompts,
    unredacted tool payloads, or human decision text. Secret-use, host-approval and
    human-decision events accept no payload, irrespective of its contents.

    Writes use short autocommit statements. A failed record write can leave an
    unreferenced blob. Exhaust or close streaming iterators to release their read
    snapshots promptly.
    """

    def __init__(self, database: Database, blobs: BlobStore) -> None:
        self._database = database
        self._blobs: _BlobAccess = blobs

    @classmethod
    def for_profile(cls, root: str | Path) -> 'SQLiteTrajectoryStore':
        """Use the same database and blob paths as the storage foundation."""
        path = Path(root) / 'evolis'
        return cls(Database(path / 'storage.sqlite3'), BlobStore(path / 'blobs'))

    def write_header(self, header: RunHeader, *, requirement_snapshot: bytes | None = None) -> None:
        """Insert once; retrying with the same header and snapshot is a no-op.

        A different record or snapshot for the same Run ID raises ValueError.
        """
        header = RunHeader.model_validate(header.model_dump(by_alias=True))
        header_json = header.model_dump_json(by_alias=True)
        with self._database.connect() as conn:
            sha = self._put_blob(conn, requirement_snapshot)
            cursor = conn.execute(
                '''INSERT INTO trajectory_run_headers (run_id, header_json, requirement_snapshot_sha)
                   SELECT ?, ?, ? WHERE NOT EXISTS (
                       SELECT 1 FROM trajectory_run_headers WHERE run_id = ?
                   )''',
                (header.run_id, header_json, sha, header.run_id),
            )
            if cursor.rowcount == 0:
                existing = _header_row(conn, header.run_id)
                if existing is None or existing[1] != sha or RunHeader.model_validate_json(existing[0]) != header:
                    raise ValueError('Trajectory run header already exists with different contents')

    def read_header(self, run_id: str) -> RunHeader | None:
        with self._database.connect() as conn:
            row = _header_row(conn, run_id)
        return RunHeader.model_validate_json(row[0]) if row is not None else None

    def read_requirement_snapshot(self, run_id: str) -> bytes | None:
        """Read the verified snapshot bytes, or None for absent snapshots or headers."""
        with self._database.connect() as conn:
            row = _header_row(conn, run_id)
        return self._get_blob(row[1]) if row is not None else None

    def iter_headers(self) -> Generator[RunHeader, None, None]:
        """Yield headers in Run ID order, without reading any snapshot blobs."""
        with self._database.connect() as conn:
            for (header_json,) in conn.execute('SELECT header_json FROM trajectory_run_headers ORDER BY run_id'):
                yield RunHeader.model_validate_json(header_json)

    def append_event(self, event: TrajectoryEvent, *, payload: bytes | None = None) -> None:
        """Append to an existing Run header; missing headers raise IntegrityError."""
        event = TrajectoryEvent.model_validate(event.model_dump(by_alias=True))
        if payload is not None and event.event_type in _NO_PAYLOAD:
            raise ValueError('This trajectory event type does not allow a payload')
        event_json = event.model_dump_json(by_alias=True)
        with self._database.connect() as conn:
            if payload is not None and _header_row(conn, event.run_id) is None:
                raise IntegrityError('Trajectory event requires an existing run header')
            sha = self._put_blob(conn, payload)
            conn.execute(
                'INSERT INTO trajectory_events (run_id, event_json, payload_sha) VALUES (?, ?, ?)',
                (event.run_id, event_json, sha),
            )

    def append_observation(self, event: TrajectoryEvent) -> bool:
        """Append metadata only; return false if no trajectory header exists."""
        event = TrajectoryEvent.model_validate(event.model_dump(by_alias=True))
        with self._database.connect() as conn:
            cursor = conn.execute(
                '''INSERT INTO trajectory_events (run_id, event_json)
                   SELECT run_id, ? FROM trajectory_run_headers WHERE run_id = ?''',
                (event.model_dump_json(by_alias=True), event.run_id),
            )
            return cursor.rowcount == 1

    def iter_events(self, run_id: str) -> Generator[TrajectoryEvent, None, None]:
        """Yield envelopes only, in append order rather than timestamp order."""
        with closing(self._iter_event_rows(run_id)) as rows:
            for event, _ in rows:
                yield event

    def iter_events_with_payloads(self, run_id: str) -> Generator[tuple[TrajectoryEvent, bytes | None], None, None]:
        """Opt in to reading and verifying payload bytes alongside their envelopes."""
        with closing(self._iter_event_rows(run_id)) as rows:
            for event, sha in rows:
                yield event, self._get_blob(sha)

    def _iter_event_rows(self, run_id: str) -> Generator[tuple[TrajectoryEvent, str | None], None, None]:
        with self._database.connect() as conn:
            for event_json, sha in conn.execute(
                'SELECT event_json, payload_sha FROM trajectory_events WHERE run_id = ? ORDER BY event_id',
                (run_id,),
            ):
                yield TrajectoryEvent.model_validate_json(event_json), sha

    def _put_blob(self, conn: Connection, payload: bytes | None) -> str | None:
        return self._blobs.put(conn, payload) if payload is not None else None

    def _get_blob(self, sha: str | None) -> bytes | None:
        return self._blobs.get(sha) if sha is not None else None
