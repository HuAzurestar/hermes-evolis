"""Profile-level trajectory log. SQLite is a replaceable index, not a second source."""

from collections.abc import Iterator, Mapping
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

_LEGACY_SCHEMA = 'evolis.trajectory/v1'
SCHEMA = 'evolis.trajectory/v2'
INDEX_VERSION = 2
DEFAULT_BLOB_THRESHOLD = 8192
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
_INDEX_FIELDS = ('offset', 'end_offset', *_METADATA, *TOKEN_FIELDS, *_STRUCTURED_METADATA)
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


class TrajectoryStore:
    def __init__(self, profile_home, *, blob_threshold=DEFAULT_BLOB_THRESHOLD):
        self.root = Path(profile_home) / 'trajectory'
        self.log = self.root / 'events.jsonl'
        self.index = self.root / 'index.sqlite3'
        self.blobs = self.root / 'blobs'
        self.blob_threshold = blob_threshold

    def _prepare(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)

    def _connect(self):
        # All callers hold writer.lock. Rebuild an old derived schema and replay
        # the JSONL in the same SQLite transaction; never migrate the log/blobs.
        db = sqlite3.connect(self.index)
        try:
            version, = db.execute('PRAGMA user_version').fetchone()
            if version != INDEX_VERSION:
                if version not in (0, 1):
                    raise ValueError('unsupported trajectory index version')
                db.execute('BEGIN IMMEDIATE')
                db.execute('DROP TABLE IF EXISTS events')
                columns = ', '.join(f'{name} TEXT' for name in (*INDEX_DIMENSIONS, 'summary', 'checkout_action',
                                                               *_STRUCTURED_METADATA))
                counts = ', '.join(f'{name} INTEGER' for name in ('duration_ms', *TOKEN_FIELDS))
                db.execute(f'''CREATE TABLE events (
                    event_id TEXT PRIMARY KEY, offset INTEGER NOT NULL UNIQUE, end_offset INTEGER NOT NULL,
                    schema TEXT NOT NULL, observed_at TEXT NOT NULL, {columns}, {counts})''')
                db.execute('CREATE INDEX events_by_observed_at ON events (observed_at, offset)')
                for name in INDEX_DIMENSIONS:
                    db.execute(f'CREATE INDEX events_by_{name} ON events ({name}, observed_at, offset)')
                db.execute(f'PRAGMA user_version = {INDEX_VERSION}')
        except BaseException:
            db.close()
            raise
        return db

    @staticmethod
    def _index(db, event, offset, end):
        # Recover known IDs from legacy inline events without depending on blobs
        # (which can be missing or damaged independently of the metadata index).
        if event['schema'] == _LEGACY_SCHEMA:
            payload = event.get('payload')
            event = {'checkout_action': _checkout_action(event, payload), **_correlation(payload), **event}
        usage = event.get('usage', {})
        values = (offset, end, event['event_id'], event['schema'], event['observed_at'],
                  *(event.get(key) for key in _METADATA[3:]),
                  *(usage.get(key) for key in TOKEN_FIELDS),
                  *(_json(event[key]).decode('ascii') if key in event else None for key in _STRUCTURED_METADATA))
        db.execute(f'INSERT INTO events ({", ".join(_INDEX_FIELDS)}) '
                   f'VALUES ({", ".join("?" for _ in _INDEX_FIELDS)})', values)

    def _sync(self, db, stream, *, repair_tail=False):
        # If a process stops after appending but before SQLite commit, replay only the tail.
        offset = db.execute('SELECT end_offset FROM events ORDER BY offset DESC LIMIT 1').fetchone()
        offset = offset[0] if offset else 0
        if stream.seek(0, os.SEEK_END) < offset:
            raise ValueError('trajectory index is ahead of the log; rebuild the index')
        stream.seek(offset)
        while line := stream.readline():
            end = stream.tell()
            if not line.endswith(b'\n'):
                if repair_tail:
                    stream.truncate(offset)
                break  # A torn final append was never a committed JSONL record.
            event = json.loads(line)
            if event.get('schema') not in (_LEGACY_SCHEMA, SCHEMA):
                raise ValueError('unsupported trajectory event schema')
            self._index(db, event, offset, end)
            offset = end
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

    def _write_payload(self, kind, payload, data):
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

    def append(self, *, track, kind, trajectory_id, payload=None, usage=None, duration_ms=None,
               summary=None, observed_at=None, fingerprints=None, active_skills=None, **dimensions):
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
        if fingerprints is not None and (not isinstance(fingerprints, Mapping) or
                any(not isinstance(key, str) or not isinstance(value, str) or not value.strip()
                    for key, value in fingerprints.items())):
            raise ValueError('trajectory fingerprints must map names to nonempty strings')
        if active_skills is not None and (not isinstance(active_skills, (list, tuple)) or
                any(not isinstance(value, str) or not value.strip() for value in active_skills)):
            raise ValueError('trajectory active skills must be a list of nonempty strings')
        usage = {} if usage is None else usage
        if not isinstance(usage, Mapping) or set(usage) - set(TOKEN_FIELDS):
            raise ValueError('unknown trajectory token field')
        safe_payload = redact(payload)
        event = {'schema': SCHEMA, 'event_id': uuid4().hex, 'observed_at': _time(observed_at),
                 **_correlation(safe_payload), **cast(dict, redact(tags)),
                 'usage': {key: _count(usage.get(key)) for key in TOKEN_FIELDS},
                 'duration_ms': _count(duration_ms)}
        if summary is not None:
            event['summary'] = _redact_text(summary)
        if fingerprints is not None:
            event['fingerprints'] = redact(fingerprints)
        if active_skills is not None:
            event['active_skills'] = redact(active_skills)
        if action := _checkout_action(event, safe_payload):
            event['checkout_action'] = action
        data = _json(safe_payload)
        self._prepare()
        with _writer_lock(self.root / 'writer.lock'), closing(self._connect()) as db, db:
            with self.log.open('a+b') as stream:
                offset = self._sync(db, stream, repair_tail=True)
                if len(data) > self.blob_threshold:
                    event['payload_ref'] = self._write_payload(kind, safe_payload, data)
                else:
                    event['payload'] = safe_payload
                stream.write(_json(event) + b'\n')
                stream.flush()
                os.fsync(stream.fileno())
                self._index(db, event, offset, stream.tell())
        return event['event_id']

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

    def _select(self, columns, start, end, filters):
        if set(filters) - (set(INDEX_DIMENSIONS) | {'event_id'}):
            raise ValueError('unknown trajectory filter')
        where = [f'{key} IS ?' for key in filters]
        params = list(filters.values())
        for value, comparator in ((start, '>='), (end, '<')):
            if value is not None:
                where.append(f'observed_at {comparator} ?')
                params.append(_time(value))
        if not self.log.exists():
            return []
        sql = 'SELECT ' + ', '.join(columns) + ' FROM events'
        if where:
            sql += ' WHERE ' + ' AND '.join(where)
        # Copy just the projection under writer.lock; release it before handing
        # rows to the caller. Published lines are immutable.
        with _writer_lock(self.root / 'writer.lock'), closing(self._connect()) as db, db:
            with self.log.open('rb') as stream:
                self._sync(db, stream)
            return db.execute(sql + ' ORDER BY observed_at, offset', params).fetchall()

    def published_events(self) -> Iterator[dict[str, Any]]:
        """Read complete log lines without creating or repairing the SQLite index."""
        try:
            stream = self.log.open('rb')
        except FileNotFoundError:
            return
        with stream:
            for line in stream:
                if not line.endswith(b'\n'):
                    break  # Concurrent writer or an abandoned partial tail.
                yield json.loads(line)

    def metadata_events(self, *, start=None, end=None, **filters):
        """Read indexed envelopes (including usage/duration), without reading payloads.

        Synchronization may replay unindexed JSONL records; after that only SQL
        rows are read. Absent dimensions and summary are returned as null.
        """
        for row in self._select((*_METADATA, *TOKEN_FIELDS, *_STRUCTURED_METADATA), start, end, filters):
            event: dict[str, Any] = dict(zip(_METADATA, row))
            event['usage'] = dict(zip(TOKEN_FIELDS, row[len(_METADATA):]))
            for key, value in zip(_STRUCTURED_METADATA, row[-len(_STRUCTURED_METADATA):]):
                if value is not None:
                    event[key] = json.loads(value)
            yield event

    def events(self, *, start=None, end=None, **filters):
        """Stream full event envelopes by UTC time (inclusive start, exclusive end)."""
        offsets = self._select(('offset',), start, end, filters)
        if not offsets:
            return
        with self.log.open('rb') as stream:
            for offset, in offsets:
                stream.seek(offset)
                yield json.loads(stream.readline())
