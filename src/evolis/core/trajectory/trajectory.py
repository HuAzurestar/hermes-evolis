"""Profile-level trajectory log. SQLite is a replaceable index, not a second source."""

from collections.abc import Generator, Iterator, Mapping, Sequence
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
from tempfile import NamedTemporaryFile
from typing import Any, cast
from uuid import uuid4

from ..run_store import _writer_lock
from .log_segments import LogSegment, compact_segments, create_segment, list_segments, records_at
from .tree_index import create_tree_index, index_tree_event

_LEGACY_SCHEMA = 'evolis.trajectory/v1'
SCHEMA = 'evolis.trajectory/v2'
INDEX_VERSION = 3
DEFAULT_BLOB_THRESHOLD = 2048
DEFAULT_LOG_SEGMENT_BYTES = 64 * 1024 * 1024
TRACKS = frozenset(('agent', 'evolis'))
OUTCOMES = frozenset(('ok', 'error', 'denied', 'blocked', 'interrupted'))
TOKEN_FIELDS = ('input_tokens', 'output_tokens', 'cache_read_tokens',
                'cache_write_tokens', 'reasoning_tokens')
_CORRELATION = ('api_request_id', 'tool_call_id')
DIMENSIONS = ('track', 'kind', 'trajectory_id', 'run_id', 'session_id', 'turn_id',
              'workflow', 'task', 'prompt', 'skill', 'tool', 'outcome', 'error_kind',
              'provider', 'model', 'agent_runtime')
INDEX_DIMENSIONS = (*DIMENSIONS, 'claim_id', *_CORRELATION)
_METADATA = ('event_id', 'schema', 'observed_at', *INDEX_DIMENSIONS, 'summary', 'duration_ms', 'checkout_action')
_STRUCTURED_METADATA = ('fingerprints', 'active_skills')
_DIAGNOSTIC_FIELDS = ('error_class', 'friction_code', 'subtype')
_INDEX_FIELDS = ('offset', 'end_offset', *_METADATA, *TOKEN_FIELDS, *_STRUCTURED_METADATA,
                 *_DIAGNOSTIC_FIELDS, 'revision')
_HISTORY_FORMAT = 'request-history/v1'
_HISTORY_PATHS = tuple(prefix + (key,) for prefix in (('request',), ('request', 'body'))
                       for key in ('messages', 'input'))
_REDACTED = '[REDACTED]'
_SECRET_FIELD = re.compile(
    r'(?:^|_)(?:password|passwd|secret|(?:api|access|auth|private|client|signing)_?key|'
    r'(?:access_?|refresh_?|auth_?|bearer_?|id_?|session_?)?token|authorization|cookie|credentials?)$',
    re.I,
)
_INLINE_SECRET = re.compile(
    r'(?i)(?P<label>\b(?:[\w-]*[_-])?(?:password|passwd|secret|api[_-]?key|'
    r'(?:access|refresh|auth|bearer|session)[_-]?token|token|credentials?)'
    r'["\']?[ \t]*(?:[:=][ \t]*|(?<=--token) +))'
    r'(?P<value>"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|[^\s,;&"\'}]+)'
)
_AUTH = re.compile(r'(?i)\bbearer[ \t]+[a-z0-9._~+/=-]{4,}')
_SECRET_HEADER = re.compile(r'(?im)^((?:authorization|proxy-authorization|cookie|set-cookie|x-api-key):[ \t]*)[^\r\n]*')
_TOKEN = re.compile(r'\b(?:sk-(?:proj-|ant-)?[a-zA-Z0-9_-]{16,}|gh[pousr]_[a-zA-Z0-9]{16,}|'
                    r'github_pat_[a-zA-Z0-9_]{16,}|mul_[a-zA-Z0-9_-]{12,}|'
                    r'xox[baprs]-[a-zA-Z0-9-]{12,})\b')
_URL_AUTH = re.compile(r'(?<=://)[^\s/@]+:[^\s/@]+(?=@)')
_PRIVATE_KEY = re.compile(r'-----BEGIN ([A-Z ]*PRIVATE KEY)-----[\s\S]*?-----END \1-----')


def _redact_text(value):
    def replace(match):
        raw = match['value']
        quote = raw[0] if raw[0] in ('"', "'") else ''
        return match['label'] + quote + _REDACTED + quote

    value = _AUTH.sub(_REDACTED, _SECRET_HEADER.sub(r'\g<1>' + _REDACTED, value))
    value = _INLINE_SECRET.sub(replace, value)
    return _PRIVATE_KEY.sub(_REDACTED, _URL_AUTH.sub(_REDACTED, _TOKEN.sub(_REDACTED, value)))


def redact(value):
    """Keep JSON data unchanged except recognized credential fields and substrings."""
    if isinstance(value, str):
        return _redact_text(value)
    if isinstance(value, Mapping):
        result = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError('trajectory object keys must be strings')
            safe_key = _redact_text(key)
            if safe_key in result:
                raise ValueError('trajectory object keys collide after redaction')
            normalized = re.sub(r'(?<=[a-z0-9])(?=[A-Z])', '_', key).replace('-', '_')
            result[safe_key] = _REDACTED if _SECRET_FIELD.search(normalized) else redact(item)
        return result
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    if value is None or type(value) in (bool, int, float):
        return value
    raise ValueError('trajectory payload must be JSON data')


def _json(value):
    return json.dumps(value, ensure_ascii=True, separators=(',', ':'), allow_nan=False).encode('ascii')


def _time(value=None):
    if value is not None and value.endswith('Z'):
        value = value[:-1] + '+00:00'  # fromisoformat on Python 3.10 does not accept Z.
    moment = datetime.now(timezone.utc) if value is None else datetime.fromisoformat(value)
    if moment.utcoffset() is None:
        raise ValueError('trajectory timestamps require a timezone')
    return moment.astimezone(timezone.utc).isoformat(timespec='microseconds')


def _count(value):
    if value is not None and (type(value) is not int or not 0 <= value <= 2**63 - 1):
        raise ValueError('trajectory counts must be nonnegative integers or null')
    return value


def _correlation(payload):
    if not isinstance(payload, Mapping):
        return {}
    return {key: value for key in _CORRELATION
            if isinstance(value := payload.get(key), str) and value.strip()}


def _checkout_action(event, payload):
    if (event.get('track'), event.get('kind')) == ('evolis', 'task.checkout') and isinstance(payload, dict):
        decision = payload.get('decision')
        if isinstance(decision, dict) and (action := decision.get('action')) in (
                'claim', 'attempt', 'success', 'fail', 'blocked', 'revise'):
            return action
    return None


def _recorded_revision(event: Mapping[str, Any], payload: Any) -> int | None:
    revision = (cast(dict[str, Any], payload).get('revision')
                if event.get('track') == 'evolis' and isinstance(payload, dict) else None)
    if type(revision) is not int:
        revision = event.get('revision')
    return revision if type(revision) is int and 0 <= revision <= 2**63 - 1 else None


def _validate_asset_labels(fingerprints: Any, active_skills: Any) -> None:
    if fingerprints is not None and (not isinstance(fingerprints, Mapping) or
            any(not isinstance(key, str) or not isinstance(value, str) or not value.strip()
                for key, value in cast(Mapping[Any, Any], fingerprints).items())):
        raise ValueError('trajectory fingerprints must map names to nonempty strings')
    if active_skills is not None and (not isinstance(active_skills, (list, tuple)) or
            any(not isinstance(value, str) or not value.strip() for value in cast(Sequence[Any], active_skills))):
        raise ValueError('trajectory active skills must be a list of nonempty strings')


def _usage_fields(value: Any) -> dict[str, int | None]:
    if value is None:
        return dict.fromkeys(TOKEN_FIELDS)
    if not isinstance(value, Mapping):
        raise ValueError('unknown trajectory token field')
    fields = cast(Mapping[str, Any], value)
    if set(fields) - set(TOKEN_FIELDS):
        raise ValueError('unknown trajectory token field')
    return {key: _count(fields.get(key)) for key in TOKEN_FIELDS}


class TrajectoryStore:
    def __init__(self, profile_home: str | os.PathLike[str], *, blob_threshold: int = DEFAULT_BLOB_THRESHOLD,
                 segment_bytes: int = DEFAULT_LOG_SEGMENT_BYTES):
        self.root = Path(profile_home) / 'trajectory'
        self.log = self.root / 'events.jsonl'
        self.index = self.root / 'index.sqlite3'
        self.blobs = self.root / 'blobs'
        self.blob_threshold = blob_threshold
        if segment_bytes <= 0:
            raise ValueError('trajectory segment size must be positive')
        self.segment_bytes = segment_bytes

    def has_history(self) -> bool:
        return self.log.exists() or LogSegment(0, self.log).compressed.exists() or (self.root / 'segments').exists()

    def _prepare(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)

    def _connect(self):
        # All callers hold writer.lock. Rebuild an old derived schema and replay
        # the JSONL in the same SQLite transaction; never migrate the log/blobs.
        db = sqlite3.connect(self.index)
        try:
            version, = db.execute('PRAGMA user_version').fetchone()
            if version != INDEX_VERSION:
                if version not in (0, 1, 2):
                    raise ValueError('unsupported trajectory index version')
                db.execute('BEGIN IMMEDIATE')
                db.execute('DROP TABLE IF EXISTS events')
                columns = ', '.join(f'{name} TEXT' for name in (*INDEX_DIMENSIONS, 'summary', 'checkout_action',
                                                               *_STRUCTURED_METADATA, *_DIAGNOSTIC_FIELDS))
                counts = ', '.join(f'{name} INTEGER' for name in ('duration_ms', *TOKEN_FIELDS, 'revision'))
                db.execute(f'''CREATE TABLE events (
                    event_id TEXT PRIMARY KEY, offset INTEGER NOT NULL UNIQUE, end_offset INTEGER NOT NULL,
                    schema TEXT NOT NULL, observed_at TEXT NOT NULL, {columns}, {counts})''')
                db.execute('CREATE INDEX events_by_observed_at ON events (observed_at, offset)')
                for name in INDEX_DIMENSIONS:
                    db.execute(f'CREATE INDEX events_by_{name} ON events ({name}, observed_at, offset)')
                # The Dashboard cursor uses event ID, not append order, to break timestamp ties.
                db.execute('CREATE INDEX events_run_cursor ON events (run_id, observed_at, event_id)')
                create_tree_index(db)
                db.execute(f'PRAGMA user_version = {INDEX_VERSION}')
        except BaseException:
            db.close()
            raise
        return db

    @staticmethod
    def _index(db: sqlite3.Connection, event: dict[str, Any], offset: int, end: int) -> None:
        # Recover known IDs from legacy inline events without depending on blobs
        # (which can be missing or damaged independently of the metadata index).
        if event['schema'] == _LEGACY_SCHEMA:
            payload = event.get('payload')
            event = {'checkout_action': _checkout_action(event, payload), **_correlation(payload), **event}
        usage = event.get('usage', {})
        values = (offset, end, event['event_id'], event['schema'], event['observed_at'],
                  *(event.get(key) for key in _METADATA[3:]),
                  *(usage.get(key) for key in TOKEN_FIELDS),
                  *(_json(event[key]).decode('ascii') if key in event else None for key in _STRUCTURED_METADATA),
                  *(event[key] if isinstance(event.get(key), str) else None for key in _DIAGNOSTIC_FIELDS),
                  _recorded_revision(event, event.get('payload')))
        db.execute(f'INSERT INTO events ({", ".join(_INDEX_FIELDS)}) '
                   f'VALUES ({", ".join("?" for _ in _INDEX_FIELDS)})', values)
        index_tree_event(db, event)

    def _sync(self, db: sqlite3.Connection, segments: Sequence[LogSegment], *, repair_tail: bool = False) -> int:
        # If a process stops after appending but before SQLite commit, replay only the tail.
        if not segments:
            raise ValueError('trajectory log is missing its active segment')
        offset = db.execute('SELECT end_offset FROM events ORDER BY offset DESC LIMIT 1').fetchone()
        offset = cast(int, offset[0]) if offset else 0
        active = segments[-1]
        if active.start + active.raw.stat().st_size < offset:
            raise ValueError('trajectory index is ahead of the log; rebuild the index')
        for current, following in zip(segments, segments[1:], strict=False):
            if offset < following.start:
                offset = self._replay_segment(db, current, offset, closed_at=following.start)
        return self._replay_segment(db, active, offset, repair_tail=repair_tail)

    def _replay_segment(self, db: sqlite3.Connection, segment: LogSegment, offset: int, *,
                        repair_tail: bool = False, closed_at: int | None = None) -> int:
        if offset < segment.start:
            raise ValueError('trajectory log is missing a segment')
        with segment.raw.open('r+b') if repair_tail else segment.open() as stream:
            stream.seek(offset - segment.start)
            while line := stream.readline():
                if not line.endswith(b'\n'):
                    if repair_tail:
                        stream.truncate(offset - segment.start)
                    break  # A torn final append was never a committed JSONL record.
                event = json.loads(line)
                if event.get('schema') not in (_LEGACY_SCHEMA, SCHEMA):
                    raise ValueError('unsupported trajectory event schema')
                end = segment.start + stream.tell()
                self._index(db, event, offset, end)
                offset = end
        if closed_at is not None and offset != closed_at:
            raise ValueError('trajectory archive length does not match its logical range')
        return offset

    def _write_blob(self, data):
        digest = sha256(data).hexdigest()
        self.blobs.mkdir(mode=0o700, exist_ok=True)
        destination = self.blobs / f'{digest}.json'
        if not destination.exists():
            with NamedTemporaryFile(dir=self.blobs, delete=False) as tmp:
                staged = Path(tmp.name)
                try:
                    tmp.write(data)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                    tmp.close()
                    os.replace(staged, destination)
                finally:
                    staged.unlink(missing_ok=True)
        return {'sha256': digest, 'bytes': len(data)}

    def _write_payload(self, kind: str, payload: Any, data: bytes) -> dict[str, str | int]:
        if kind == 'llm.request' and isinstance(payload, dict):
            # _json receives already-redacted data. Replace only recognized lists
            # at exact provider request paths, not arbitrary nested user data.
            histories = []
            for path in _HISTORY_PATHS:
                parent = payload
                for key in path[:-1]:
                    parent = parent.get(key) if isinstance(parent, dict) else None
                key = path[-1]
                if isinstance(parent, dict) and isinstance(items := parent.get(key), list) and items:
                    refs = [self._write_blob(_json(item)) for item in items]
                    histories.append({'path': path, 'items': refs})
                    parent[key] = None  # Preserve object key order for raw views.
            if histories:
                manifest = self._write_blob(_json({'payload': payload, 'histories': histories}))
                return {**manifest, 'format': _HISTORY_FORMAT}
        return self._write_blob(data)

    def append(self, *, track: str, kind: str, trajectory_id: str, payload: Any = None,
               usage: Any = None, duration_ms: Any = None, summary: Any = None, observed_at: Any = None,
               fingerprints: Any = None, active_skills: Any = None,
               **dimensions: Any) -> str:
        if set(dimensions) - (set(INDEX_DIMENSIONS) - {'kind', 'track', 'trajectory_id'}):
            raise ValueError('unknown trajectory dimension')
        if track not in TRACKS or not kind or not trajectory_id:
            raise ValueError('track, kind and trajectory_id are required')
        tags = {**dimensions, 'kind': kind, 'track': track, 'trajectory_id': trajectory_id}
        if any(value is not None and (not isinstance(value, str) or not value.strip())
               for value in tags.values()):
            raise ValueError('trajectory dimensions must be nonempty strings or null')
        if tags.get('outcome') is not None and tags['outcome'] not in OUTCOMES:
            raise ValueError('unknown trajectory outcome')
        if summary is not None and not isinstance(summary, str):
            raise ValueError('trajectory summary must be text or null')
        _validate_asset_labels(fingerprints, active_skills)
        safe_payload = cast(Any, redact(payload))
        event_id = uuid4().hex
        event: dict[str, Any] = {'schema': SCHEMA, 'event_id': event_id, 'observed_at': _time(observed_at),
                                 **_correlation(safe_payload), **cast(dict[str, Any], redact(tags)),
                                 'usage': _usage_fields(usage), 'duration_ms': _count(duration_ms)}
        if summary is not None:
            event['summary'] = _redact_text(summary)
        if fingerprints is not None:
            event['fingerprints'] = redact(fingerprints)
        if active_skills is not None:
            event['active_skills'] = redact(active_skills)
        if action := _checkout_action(event, safe_payload):
            event['checkout_action'] = action
        self._append_record(event, safe_payload)
        return event_id

    def _append_record(self, event: dict[str, Any], payload: Any) -> None:
        data = _json(payload)
        self._prepare()
        with _writer_lock(self.root / 'writer.lock'), closing(self._connect()) as db, db:
            segments = list_segments(self.log)
            if not segments:
                self.log.touch(mode=0o600)
                segments = [LogSegment(0, self.log)]
            offset = self._sync(db, segments, repair_tail=True)
            if len(data) > self.blob_threshold:
                if (revision := _recorded_revision(event, payload)) is not None:
                    event['revision'] = revision
                event['payload_ref'] = self._write_payload(event['kind'], payload, data)
            else:
                event['payload'] = payload
            record = _json(event) + b'\n'
            active = segments[-1]
            if offset > active.start and offset - active.start + len(record) > self.segment_bytes:
                active = create_segment(self.log, offset)
            with active.raw.open('ab') as stream:
                stream.write(record)
                stream.flush()
                os.fsync(stream.fileno())
            self._index(db, event, offset, offset + len(record))

    def compact(self) -> tuple[int, int]:
        """Seal the active log, then compress closed segments; never expire records."""
        if not self.has_history():
            return 0, 0
        with _writer_lock(self.root / 'writer.lock'), closing(self._connect()) as db, db:
            segments = list_segments(self.log)
            offset = self._sync(db, segments, repair_tail=True)
            if offset > segments[-1].start:
                segments.append(create_segment(self.log, offset))
            return compact_segments(segments[:-1])

    def _read_blob(self, ref):
        digest = ref.get('sha256') if isinstance(ref, dict) else None
        if not isinstance(digest, str) or not re.fullmatch('[a-f0-9]{64}', digest):
            raise ValueError('invalid trajectory blob reference')
        data = (self.blobs / f'{digest}.json').read_bytes()
        if len(data) != ref.get('bytes') or sha256(data).hexdigest() != digest:
            raise ValueError('trajectory blob verification failed')
        return json.loads(data)

    def resolve_payload(self, event):
        if 'payload' in event:
            return event['payload']
        ref = event['payload_ref']
        data = self._read_blob(ref)
        if 'format' not in ref:
            return data
        if ref['format'] != _HISTORY_FORMAT:
            raise ValueError('unsupported trajectory blob format')
        payload = data['payload']
        for history in data['histories']:
            path = tuple(history['path'])
            if path not in _HISTORY_PATHS:
                raise ValueError('invalid trajectory history path')
            parent = payload
            for key in path[:-1]:
                parent = parent[key]
            parent[path[-1]] = [self._read_blob(item) for item in history['items']]
        return payload

    def _select(
        self, columns: Sequence[str], start: str | None, end: str | None,
        filters: Mapping[str, Any], *, committed: bool = False,
    ) -> list[tuple[Any, ...]]:
        if set(filters) - (set(INDEX_DIMENSIONS) | {'event_id'}):
            raise ValueError('unknown trajectory filter')
        where = [f'{key} IS ?' for key in filters]
        params = list(filters.values())
        for value, comparator in ((start, '>='), (end, '<')):
            if value is not None:
                where.append(f'observed_at {comparator} ?')
                params.append(_time(value))
        if not self.has_history():
            return []
        sql = 'SELECT ' + ', '.join(columns) + ' FROM events'
        if where:
            sql += ' WHERE ' + ' AND '.join(where)
        sql += ' ORDER BY observed_at, offset'
        if committed:
            return self._committed_rows(sql, params)
        # Copy just the projection under writer.lock; release it before handing
        # rows to the caller. Published lines are immutable.
        with _writer_lock(self.root / 'writer.lock'), closing(self._connect()) as db, db:
            self._sync(db, list_segments(self.log))
            return db.execute(sql, params).fetchall()

    def _committed_rows(self, sql: str, params: list[Any]) -> list[tuple[Any, ...]]:
        if not self.index.is_file():
            raise OSError('Trajectory index unavailable')
        with closing(sqlite3.connect(f'{self.index.absolute().as_uri()}?mode=ro', uri=True)) as db:
            db.execute('BEGIN')
            if db.execute('PRAGMA user_version').fetchone()[0] not in (2, INDEX_VERSION):
                raise OSError('Trajectory index unavailable')
            return db.execute(sql, params).fetchall()

    def recent_committed_events(self, run_id: str, track: str, kind: str, task: str | None,
                                *, limit: int) -> Iterator[dict[str, Any]]:
        """Seek to selected committed records without repairing the log or index."""
        if not self.has_history():
            return
        rows = self._committed_rows(
            'SELECT offset, event_id FROM events WHERE run_id = ? AND track = ? AND kind = ? AND task IS ? '
            'ORDER BY observed_at DESC, offset DESC LIMIT ?', [run_id, track, kind, task, limit],
        )
        if not rows:
            return
        by_offset = sorted(rows)
        records = records_at(list_segments(self.log), (row[0] for row in by_offset))
        events: dict[str, dict[str, Any]] = {}
        for (_, event_id), raw in zip(by_offset, records, strict=True):
            event: dict[str, Any] = json.loads(raw)
            if event['event_id'] != event_id:
                raise OSError('Trajectory record changed')
            events[event_id] = event
        for _, event_id in rows:
            yield events[event_id]

    def published_events(self) -> Iterator[dict[str, Any]]:
        """Read complete log lines without creating or repairing the SQLite index."""
        for segment in list_segments(self.log):
            with segment.open() as stream:
                while line := stream.readline():
                    if not line.endswith(b'\n'):
                        return  # Concurrent writer or an abandoned partial tail.
                    yield json.loads(line)

    def metadata_events(
        self, *, start: str | None = None, end: str | None = None, committed: bool = False, **filters: Any,
    ) -> Iterator[dict[str, Any]]:
        """Read indexed envelopes (including usage/duration), without reading payloads.

        By default synchronize the index first. With committed=True, read only
        the published index, without replay, migration, or a writer lock.
        """
        columns = (*_METADATA, *TOKEN_FIELDS, *_STRUCTURED_METADATA)
        for row in self._select(columns, start, end, filters, committed=committed):
            event: dict[str, Any] = dict(zip(_METADATA, row))
            event['usage'] = dict(zip(TOKEN_FIELDS, row[len(_METADATA):]))
            for key, value in zip(_STRUCTURED_METADATA, row[-len(_STRUCTURED_METADATA):]):
                if value is not None:
                    event[key] = json.loads(value)
            yield event

    def events(
        self, *, start: str | None = None, end: str | None = None, **filters: Any,
    ) -> Generator[dict[str, Any], None, None]:
        """Stream full event envelopes by UTC time (inclusive start, exclusive end)."""
        offsets = cast(list[tuple[int]], self._select(('offset',), start, end, filters))
        if not offsets:
            return
        with _writer_lock(self.root / 'writer.lock'):
            segments = list_segments(self.log)
        for record in records_at(segments, (offset for offset, in offsets)):
            yield json.loads(record)
