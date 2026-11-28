"""Profile-level trajectory log. SQLite is a replaceable index, not a second source."""

from collections.abc import Mapping
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
from tempfile import NamedTemporaryFile
from typing import cast
from uuid import uuid4

from .run_store import _writer_lock

SCHEMA = 'evolis.trajectory/v1'
TRACKS = frozenset(('agent', 'evolis'))
OUTCOMES = frozenset(('ok', 'error', 'denied', 'blocked', 'interrupted'))
TOKEN_FIELDS = ('input_tokens', 'output_tokens', 'cache_read_tokens',
                'cache_write_tokens', 'reasoning_tokens')
DIMENSIONS = ('track', 'kind', 'trajectory_id', 'run_id', 'session_id', 'turn_id',
              'workflow', 'task', 'prompt', 'skill', 'tool', 'outcome', 'error_kind',
              'provider', 'model', 'agent_runtime')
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
_AUTH = re.compile(r'(?i)\b(?:bearer|basic)[ \t]+[a-z0-9._~+/=-]{4,}')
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


class TrajectoryStore:
    def __init__(self, profile_home, *, blob_threshold=65536):
        self.root = Path(profile_home) / 'trajectory'
        self.log = self.root / 'events.jsonl'
        self.index = self.root / 'index.sqlite3'
        self.blobs = self.root / 'blobs'
        self.blob_threshold = blob_threshold

    def _prepare(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)

    def _connect(self):
        db = sqlite3.connect(self.index)
        try:
            columns = ', '.join(f'{name} TEXT' for name in DIMENSIONS)
            db.execute(f'''CREATE TABLE IF NOT EXISTS events (
                event_id TEXT PRIMARY KEY, offset INTEGER NOT NULL UNIQUE, end_offset INTEGER NOT NULL,
                observed_at TEXT NOT NULL, {columns})''')
            for name in ('observed_at', *DIMENSIONS):
                db.execute(f'CREATE INDEX IF NOT EXISTS events_by_{name} ON events ({name}, offset)')
        except BaseException:
            db.close()
            raise
        return db

    @staticmethod
    def _index(db, event, offset, end):
        keys = ('event_id', 'offset', 'end_offset', 'observed_at', *DIMENSIONS)
        values = (event['event_id'], offset, end, event['observed_at'],
                  *(event.get(key) for key in DIMENSIONS))
        db.execute(f'INSERT INTO events ({", ".join(keys)}) VALUES ({", ".join("?" for _ in keys)})', values)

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
            if event.get('schema') != SCHEMA:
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

    def append(self, *, track, kind, trajectory_id, payload=None, usage=None, duration_ms=None,
               summary=None, observed_at=None, **dimensions):
        if set(dimensions) - (set(DIMENSIONS) - {'kind', 'track', 'trajectory_id'}):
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
        usage = {} if usage is None else usage
        if not isinstance(usage, Mapping) or set(usage) - set(TOKEN_FIELDS):
            raise ValueError('unknown trajectory token field')
        event = {'schema': SCHEMA, 'event_id': uuid4().hex, 'observed_at': _time(observed_at),
                 **cast(dict, redact(tags)), 'usage': {key: _count(usage.get(key)) for key in TOKEN_FIELDS},
                 'duration_ms': _count(duration_ms)}
        if summary is not None:
            event['summary'] = _redact_text(summary)
        safe_payload = redact(payload)
        data = _json(safe_payload)
        self._prepare()
        with _writer_lock(self.root / 'writer.lock'), closing(self._connect()) as db, db:
            with self.log.open('a+b') as stream:
                offset = self._sync(db, stream, repair_tail=True)
                if len(data) > self.blob_threshold:
                    event['payload_ref'] = self._write_blob(data)
                else:
                    event['payload'] = safe_payload
                stream.write(_json(event) + b'\n')
                stream.flush()
                os.fsync(stream.fileno())
                self._index(db, event, offset, stream.tell())
        return event['event_id']

    def resolve_payload(self, event):
        if 'payload' in event:
            return event['payload']
        ref = event['payload_ref']
        digest = ref['sha256']
        if not re.fullmatch('[a-f0-9]{64}', digest):
            raise ValueError('invalid trajectory blob reference')
        data = (self.blobs / f'{digest}.json').read_bytes()
        if len(data) != ref['bytes'] or sha256(data).hexdigest() != digest:
            raise ValueError('trajectory blob verification failed')
        return json.loads(data)

    def events(self, *, start=None, end=None, **filters):
        """Stream event envelopes by UTC time (inclusive start, exclusive end)."""
        if set(filters) - (set(DIMENSIONS) | {'event_id'}):
            raise ValueError('unknown trajectory filter')
        where = [f'{key} IS ?' for key in filters]
        params = list(filters.values())
        for value, comparator in ((start, '>='), (end, '<')):
            if value is not None:
                where.append(f'observed_at {comparator} ?')
                params.append(_time(value))
        if not self.log.exists():
            return
        sql = 'SELECT offset FROM events' + (' WHERE ' + ' AND '.join(where) if where else '')
        # Materialize only offsets before releasing the writer lock. Published lines are immutable.
        with _writer_lock(self.root / 'writer.lock'), closing(self._connect()) as db, db:
            with self.log.open('rb') as stream:
                self._sync(db, stream)
            offsets = [row[0] for row in db.execute(sql + ' ORDER BY observed_at, offset', params)]
        with self.log.open('rb') as stream:
            for offset in offsets:
                stream.seek(offset)
                yield json.loads(stream.readline())
