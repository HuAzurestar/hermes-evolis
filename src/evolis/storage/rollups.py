"""Disposable Dashboard projections. JSON snapshots and trajectory remain authoritative."""
import logging
import os
import re
import sqlite3
from collections import Counter
from contextlib import closing, contextmanager, suppress
from datetime import datetime, timedelta
from functools import lru_cache
from hashlib import sha256
from importlib import import_module
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic
from typing import get_args

from ..ports.trajectory import ErrorClass, FrictionCode, TrajectoryEvent  # noqa: TID252 - relocatable Hermes payload
from .rollup_wal import ensure_wal, writer_folders

__all__ = ['indexed', 'stop_index', 'refresh', 'notify_run_published', 'read_index', 'dimensions', 'metric_values',
           'installed_version']

_LOG = logging.getLogger(__name__)
_RUN = re.compile(r'[0-9a-f]{32}')
_BATCH = 256
_POLL = 1.0
_IDLE = 30.0
_INDEX = 'dashboard-rollups-v3.sqlite3'
_MILLISECOND = timedelta(milliseconds=1)
_ERRORS = get_args(ErrorClass)
_FRICTION = get_args(FrictionCode)
_LEGACY_ERRORS = {'guide_mismatch': 'state_desync', 'control_denied': 'permission_policy',
                  'timeout_or_hang': 'timeout'}
_SUBTYPES = frozenset(('host_approval_timeout', 'ci_not_triggered', 'heat_approval_not_requested',
                      'idle_spin', 'guide_mismatch', 'review_rejected', 'patch_conflict',
                      'control_denied')) | set(_ERRORS)
_TOKENS = ('input_tokens', 'output_tokens', 'cache_read_tokens', 'cache_write_tokens', 'reasoning_tokens')
_SCHEMA = '''
CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs_lite (
    run_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, source TEXT NOT NULL,
    workflow TEXT NOT NULL, version TEXT NOT NULL, repository TEXT NOT NULL,
    state TEXT NOT NULL, control_state TEXT NOT NULL, activity TEXT NOT NULL, current_task TEXT,
    created_at TEXT, updated_at TEXT, status_label TEXT, answerable INTEGER NOT NULL,
    waiting_since TEXT, answer_deadline TEXT, lease_session TEXT, ended_at TEXT
);
CREATE INDEX IF NOT EXISTS lite_created ON runs_lite (created_at DESC, run_id);
CREATE INDEX IF NOT EXISTS lite_updated ON runs_lite (updated_at DESC, run_id);
CREATE INDEX IF NOT EXISTS lite_workflow ON runs_lite (workflow, state);
CREATE TABLE IF NOT EXISTS daily_rollups (day TEXT, workflow TEXT, version TEXT, dimension TEXT, label TEXT,
    metric TEXT, amount INTEGER NOT NULL, PRIMARY KEY (dimension, day, workflow, version, label, metric)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS hotspot_counts (day TEXT, repository TEXT, workflow TEXT, version TEXT, task TEXT,
    subtype TEXT, hits INTEGER NOT NULL, PRIMARY KEY (day, repository, workflow, version, task, subtype)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS hotspot_refs (repository TEXT, workflow TEXT, task TEXT, subtype TEXT, run_id TEXT,
    revision INTEGER, day TEXT, version TEXT,
    PRIMARY KEY (repository, workflow, task, subtype, run_id, revision, day, version)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS billing (dimension TEXT, day TEXT, workflow TEXT, version TEXT, label TEXT,
    provider TEXT, model TEXT, mask INTEGER, samples INTEGER NOT NULL, input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL, cache_read_tokens INTEGER NOT NULL, cache_write_tokens INTEGER NOT NULL,
    PRIMARY KEY (dimension, day, workflow, version, label, provider, model, mask)) WITHOUT ROWID;'''
_COLUMNS = ('run_id', 'revision', 'source', 'workflow', 'version', 'repository', 'state', 'control_state',
            'activity', 'current_task', 'created_at', 'updated_at', 'status_label', 'answerable', 'waiting_since',
            'answer_deadline', 'lease_session', 'ended_at')
_UPSERT = '''INSERT INTO runs_lite VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(run_id) DO UPDATE SET
    revision=excluded.revision, source=excluded.source, workflow=excluded.workflow, version=excluded.version,
    repository=excluded.repository, state=excluded.state, control_state=excluded.control_state,
    activity=excluded.activity, current_task=excluded.current_task, created_at=excluded.created_at,
    updated_at=excluded.updated_at, status_label=excluded.status_label, answerable=excluded.answerable,
    waiting_since=excluded.waiting_since, answer_deadline=excluded.answer_deadline,
    lease_session=excluded.lease_session, ended_at=excluded.ended_at
WHERE excluded.revision >= runs_lite.revision AND excluded.source != runs_lite.source'''
_WORKERS = {}
_LOCK = Lock()


def dimensions():
    return ('workflow', 'repository', 'model', 'agent_runtime', 'task')


def metric_values(values):
    counters = ('runs_started', 'runs_completed', 'runs_failed', 'runs_cancelled', 'events', 'errors',
                'checkouts', 'reworks', 'duration_samples', 'run_duration_samples', 'human_wait_samples',
                'usage_samples', 'cost_samples')
    measures = ('duration_ms', 'run_duration_ms', 'human_wait_ms', 'cost_usd', 'cost_cny', *_TOKENS)
    return ({key: values.get(key, 0) for key in counters}
            | {key: values.get(key) for key in measures}
            | ({'run_duration_ms': None} if not values.get('run_duration_samples') else {})
            | {'error_classes': {key: values.get('error:' + key, 0) for key in _ERRORS},
               'friction_codes': {key: values.get(key, 0) for key in _FRICTION}})


@contextmanager
def read_index(root):
    """A read sees one generation; there is no mkdir, replay or index repair here."""
    path = root / 'evolis' / _INDEX
    if not path.is_file():
        yield None
        return
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.05)) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        ready = db.execute('''SELECT count(*) = 9 FROM sqlite_master WHERE (type='table' AND name IN
            ('metadata','runs_lite','daily_rollups','hotspot_counts','hotspot_refs','billing')) OR
            (type='index' AND tbl_name='runs_lite' AND name IN ('lite_created','lite_updated','lite_workflow'))''')
        yield db if ready.fetchone()[0] else None  # Legacy writers could commit only a schema prefix.


def _meta(db, key, default=None):
    row = db.execute('SELECT value FROM metadata WHERE key=?', (key,)).fetchone()
    return row[0] if row is not None else default


def _set(db, key, value):
    db.execute('INSERT OR REPLACE INTO metadata VALUES (?, ?)', (key, value))


def _delta(db, counts):
    # Keep measured zeroes; only absent keys are unknown.
    db.executemany('''INSERT INTO daily_rollups VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT DO UPDATE SET amount=amount+excluded.amount''', ((*key, n) for key, n in counts.items()))


def _run_facts(counts, row, sign):
    dims = (('workflow', row['workflow']), ('repository', row['repository']))
    if row['created_at']:
        for dimension, label in dims:
            counts[row['created_at'][:10], row['workflow'], row['version'], dimension, label, 'runs_started'] += sign
    if not row['ended_at']:
        return
    key = 'runs_' + row['control_state']
    for dimension, label in dims:
        base = row['ended_at'][:10], row['workflow'], row['version'], dimension, label
        counts[(*base, key)] += sign
        if row['created_at']:
            span = datetime.fromisoformat(row['ended_at']) - datetime.fromisoformat(row['created_at'])
            if span.days >= 0:
                counts[(*base, 'run_duration_ms')] += sign * (span // _MILLISECOND)
                counts[(*base, 'run_duration_samples')] += sign


def _write_runs(db, changed, removed=()):
    db.execute('BEGIN IMMEDIATE')
    counts = Counter()
    run_ids = (*removed, *(new['run_id'] for new in changed))
    old_rows = {run_id: db.execute('SELECT * FROM runs_lite WHERE run_id=?', (run_id,)).fetchone()
                for run_id in run_ids}
    if removed:
        _reset_events(db)
    for run_id in removed:
        if old := old_rows[run_id]:
            _run_facts(counts, old, -1)
            db.execute('DELETE FROM runs_lite WHERE run_id=?', (run_id,))
    for new in changed:
        if not db.execute(_UPSERT, [new.get(key) for key in _COLUMNS]).rowcount:
            continue
        if old := old_rows[new['run_id']]:
            _run_facts(counts, old, -1)
            if any(old[key] != new[key] for key in ('workflow', 'version', 'repository')):
                _reset_events(db)
        _run_facts(counts, new, 1)
    _delta(db, counts)


def _fingerprint(info):
    # Access time is deliberately excluded: reads can update it.
    return ':'.join(map(str, (info.st_mtime_ns, info.st_ctime_ns, info.st_ino, info.st_size)))


def _changed_run(root, path, run_id, before, project):
    source = _fingerprint(info := path.stat())
    if source == before:
        return None
    new = project(root, run_id, info.st_mtime)
    if _fingerprint(path.stat()) != source:
        raise OSError('Run changed during indexing')
    return new | {'source': source}


def _scan(root, db, project):
    runs = root / 'evolis' / 'runs'
    if not runs.is_dir():
        return False
    prior = dict(db.execute('SELECT run_id, source FROM runs_lite'))
    invalid = False
    changed = []
    with os.scandir(runs) as entries:
        for entry in entries:
            if not _RUN.fullmatch(entry.name) or not entry.is_dir(follow_symlinks=False):
                continue
            before = prior.pop(entry.name, None)
            path = runs / entry.name / 'run.json'
            try:
                new = _changed_run(root, path, entry.name, before, project)
            except FileNotFoundError:
                if before is not None:
                    prior[entry.name] = before
                continue
            except (OSError, ValueError, TypeError, KeyError):
                invalid = True
                continue
            if new is None:
                continue
            changed.append(new)
            if len(changed) >= _BATCH:
                with db:
                    _write_runs(db, changed)
                changed.clear()
    with db:
        removed = tuple(run_id for run_id in prior if not (runs / run_id / 'run.json').exists())
        _write_runs(db, changed, removed)
    return invalid


def _reset_events(db):
    _set(db, 'insights_complete', 0)
    db.execute("DELETE FROM daily_rollups WHERE metric NOT GLOB 'run*'")
    db.execute('DELETE FROM hotspot_counts')
    db.execute('DELETE FROM hotspot_refs')
    db.execute('DELETE FROM billing')
    db.execute("DELETE FROM metadata WHERE key IN ('event_offset', 'event_id', 'v1_offset', 'v1_hash')")


def _reported_tokens(event):
    return {key: event[key] for key in _TOKENS if type(event[key]) is int and event[key] >= 0}


def _event_facts(event):
    kind, track, outcome = (event[key] for key in ('kind', 'track', 'outcome'))
    facts = {'events': 1, **(event['measured'] if track == 'v1' else {})}
    error = event['error_class'] or _LEGACY_ERRORS.get(event['error_kind'])
    code = event['friction_code'] if kind == 'friction_detected' else None
    if kind == 'run.stalled_alert':
        error, code = error or 'idle_spin', 'F7'
    if error is not None and error in _ERRORS:
        facts['error:' + error] = 1
    if error in _ERRORS or outcome == 'error':
        facts['errors'] = 1
    if code is not None and code in _FRICTION:
        facts[code] = 1
    if (track, kind) == ('evolis', 'task.checkout'):
        facts['checkouts'] = 1
        facts['reworks'] = int(event['checkout_action'] == 'revise')
    if type(event['duration_ms']) is int and event['duration_ms'] >= 0:
        if kind == 'turn.finished':
            facts.update(duration_samples=1, duration_ms=event['duration_ms'])
        elif kind == 'human_wait_span':
            facts.update(human_wait_samples=1, human_wait_ms=event['duration_ms'])
    if (track, kind) == ('agent', 'llm.usage'):
        facts['usage_samples'] = 1
        facts.update(_reported_tokens(event))
    return facts, code if code in _FRICTION else None, error


def _add_event(db, event, run, counts, safe):
    day = event['observed_at'][:10]  # The trajectory index normalizes observed_at to UTC.
    task = safe(event['task'], pattern=r'[A-Za-z0-9][A-Za-z0-9_.+-]{0,127}(?:@sha256:[a-f0-9]{64})?')
    if task:
        task = task.split('@', 1)[0]
    facts, code, error = _event_facts(event)
    dims = (('workflow', run['workflow']), ('repository', run['repository']), ('task', task),
            ('model', safe(event['model'])), ('agent_runtime', safe(event['agent_runtime'])))
    for dimension, label in dims:
        for key, value in facts.items():
            counts[day, run['workflow'], run['version'], dimension, label or '', key] += value
    if code:
        subtype = next((x for x in (event['subtype'], event['error_kind'], error) if x in _SUBTYPES), code)
        hot = run['repository'], run['workflow'], task or '', subtype
        db.execute('INSERT INTO hotspot_counts VALUES (?, ?, ?, ?, ?, ?, 1) ON CONFLICT DO UPDATE SET hits=hits+1',
                   (day, *hot[:2], run['version'], *hot[2:]))
        if event['revision'] is not None:
            db.execute('INSERT OR IGNORE INTO hotspot_refs VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                       (*hot, event['run_id'], event['revision'], day, run['version']))
    if 'usage_samples' in facts and event['provider'] and event['model']:
        mask = sum(1 << i for i, token in enumerate(_TOKENS[:4]) if token in facts)
        if not mask:
            return
        db.executemany('''INSERT INTO billing VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
            ON CONFLICT DO UPDATE SET samples=samples+1, input_tokens=input_tokens+excluded.input_tokens,
                output_tokens=output_tokens+excluded.output_tokens,
                cache_read_tokens=cache_read_tokens+excluded.cache_read_tokens,
                cache_write_tokens=cache_write_tokens+excluded.cache_write_tokens''',
                       ((dimension, day, run['workflow'], run['version'], label or '',
                         event['provider'], event['model'], mask, *(facts.get(key, 0) for key in _TOKENS[:4]))
                        for dimension, label in dims))


def _legacy_batch(source, db, version):
    offset = int(_meta(db, 'event_offset', -1))
    source.execute('BEGIN')
    try:
        if source.execute('PRAGMA user_version').fetchone()[0] != version:
            return None
        rebuilding = False
        if offset >= 0:
            anchor = source.execute('SELECT event_id FROM events WHERE offset=?', (offset,)).fetchone()
            if anchor is None or anchor[0] != _meta(db, 'event_id'):
                _reset_events(db)
                rebuilding = True
                offset = -1
        return source.execute('SELECT * FROM events WHERE offset>? ORDER BY offset LIMIT ?',
                              (offset, _BATCH)).fetchall(), rebuilding
    finally:
        source.rollback()


def _prepare_legacy_index(store):
    version = 0
    if store.index.is_file():
        with closing(sqlite3.connect(store.index.as_uri() + '?mode=ro', uri=True, timeout=0.1)) as check:
            version, = check.execute('PRAGMA user_version').fetchone()
    if version in (0, 1, 2):
        next(store.metadata_events(event_id=''), None)  # Background-only rebuild.


def _sync_events(root, db, safe):
    trajectory = import_module('..core.trajectory.trajectory', __package__)  # Imports the Run writer.
    store = trajectory.TrajectoryStore(root)
    if not store.has_history():
        return False
    _prepare_legacy_index(store)
    with closing(sqlite3.connect(store.index.as_uri() + '?mode=ro', uri=True, timeout=0.1)) as source:
        source.row_factory = sqlite3.Row
        rebuilding = False
        while True:
            with db:
                db.execute('BEGIN IMMEDIATE')  # Serialize the anchor and derived updates.
                batch = _legacy_batch(source, db, trajectory.INDEX_VERSION)
                if batch is None:
                    return True
                events, reset = batch
                rebuilding |= reset
                counts = Counter()
                last = None
                pending = False
                for event in events:
                    run_id = event['run_id']
                    if run_id and _RUN.fullmatch(run_id):
                        run = db.execute('SELECT workflow, version, repository FROM runs_lite WHERE run_id=?',
                                         (run_id,)).fetchone()
                        if run is None and (root / 'evolis' / 'runs' / run_id / 'run.json').is_file():
                            pending = True  # A newly published Run has not reached this projection yet.
                            break
                        if run is not None:
                            _add_event(db, event, run, counts, safe)
                    last = event
                _delta(db, counts)
                if last is not None:
                    _set(db, 'event_offset', last['offset'])
                    _set(db, 'event_id', last['event_id'])
            if pending or len(events) < _BATCH:
                return pending or rebuilding


def _v1_batch(source, db):
    offset = int(_meta(db, 'v1_offset', 0))
    source.execute('BEGIN')
    try:
        if not source.execute("SELECT 1 FROM sqlite_master WHERE name='trajectory_events'").fetchone():
            return []
        if offset:
            anchor = source.execute('SELECT event_json FROM trajectory_events WHERE event_id=?', (offset,)).fetchone()
            if not anchor or sha256(anchor[0].encode()).hexdigest() != _meta(db, 'v1_hash'):
                _reset_events(db)
                offset = 0
        return source.execute('SELECT event_id, run_id, event_json FROM trajectory_events '
                              'WHERE event_id>? ORDER BY event_id LIMIT ?', (offset, _BATCH)).fetchall()
    finally:
        source.rollback()


def _v1_event(raw, run_id):
    observed = TrajectoryEvent.model_validate_json(raw)
    measured = {}
    if observed.duration_ms is not None and observed.event_type != 'human_wait_span':
        measured.update(duration_samples=1, duration_ms=observed.duration_ms)
    if observed.tokens is not None:
        measured['usage_samples'] = 1
        measured.update({f'{key}_tokens': value for key, value in observed.tokens.model_dump().items()
                         if value is not None})
    if observed.cost is not None:
        measured.update(cost_samples=1, cost_usd=observed.cost.usd)
    return dict(kind=observed.event_type, track='v1', outcome=None, error_class=observed.error_class,
                friction_code=observed.friction_code, error_kind=None, duration_ms=observed.duration_ms,
                checkout_action=None, subtype=None, task=None, model=observed.model_id, measured=measured,
                agent_runtime=observed.host_runtime, provider=None, run_id=run_id, revision=None,
                observed_at=observed.ts.isoformat())


def _sync_v1(root, db, safe):
    """Read validated SQLite trajectory metadata without opening blobs or migrating storage."""
    path = root / 'evolis' / 'storage.sqlite3'
    if not path.is_file():
        return False
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.1)) as source:
        while True:
            with db:
                db.execute('BEGIN IMMEDIATE')
                rows = _v1_batch(source, db)
                counts = Counter()
                last = None
                pending = False
                for number, run_id, raw in rows:
                    run = db.execute('SELECT workflow, version, repository FROM runs_lite WHERE run_id=?',
                                     (run_id,)).fetchone()
                    if (run is None and _RUN.fullmatch(run_id)
                            and (root / 'evolis' / 'runs' / run_id / 'run.json').is_file()):
                        pending = True
                        break
                    if run is not None:
                        _add_event(db, _v1_event(raw, run_id), run, counts, safe)
                    last = number, raw
                _delta(db, counts)
                if last is not None:
                    _set(db, 'v1_offset', last[0])
                    _set(db, 'v1_hash', sha256(last[1].encode()).hexdigest())
            if pending or len(rows) < _BATCH:
                return pending


def refresh(root, project, safe):
    """One background reconciliation. Metadata checks never parse unchanged snapshots."""
    for folder, staging in writer_folders(root / 'evolis', _INDEX):
        with closing(sqlite3.connect(folder / _INDEX, timeout=0.25)) as db:
            ensure_wal(db)
            if staging:
                continue  # Close the WAL seed before publication.
            db.row_factory = sqlite3.Row
            db.executescript('BEGIN IMMEDIATE;\n' + _SCHEMA + '\nCOMMIT;')
            runs_pending = _scan(root, db, project)
            v1_pending = _sync_v1(root, db, safe)
            events_pending = _sync_events(root, db, safe)
            with db:
                _set(db, 'runs_complete', int(not runs_pending))
                _set(db, 'insights_complete', int(not runs_pending and not events_pending and not v1_pending))


class _Worker:
    def __init__(self, root, project, safe):
        self.root, self.project, self.safe = root, project, safe
        self.wake = Event()
        self.stopped = Event()
        self.touched = monotonic()
        self.thread = Thread(target=self.run, name='evolis-dashboard-rollups', daemon=True)

    def run(self):
        while not self.stopped.is_set():
            try:
                refresh(self.root, self.project, self.safe)
            except Exception:
                _LOG.debug('Dashboard rollup refresh failed', exc_info=True)
            self.wake.wait(_POLL)
            self.wake.clear()
            with _LOCK:
                if _WORKERS.get(self.root) is self and monotonic() - self.touched > _IDLE:
                    _WORKERS.pop(self.root, None)
                    return


def indexed(root, project, safe):
    """Start idle-bounded async reconciliation, never wait for historical data in GET."""
    with _LOCK:
        worker = _WORKERS.get(root)
        if worker is not None:
            worker.touched = monotonic()
            return
        worker = _Worker(root, project, safe)
        _WORKERS[root] = worker
        try:
            worker.thread.start()
        except RuntimeError:
            _WORKERS.pop(root, None)
            _LOG.debug('Could not start Dashboard rollup refresh', exc_info=True)


def stop_index(root):
    with _LOCK:
        worker = _WORKERS.pop(root, None)
        if worker is None:
            return
        worker.stopped.set()
        worker.wake.set()
    worker.thread.join()


def notify_run_published(root: Path) -> None:
    """A hint only, after atomic publication. No stat, SQLite, scan or thread start."""
    worker = _WORKERS.get(root)
    if worker is not None:
        with suppress(Exception):
            worker.wake.set()


@lru_cache(maxsize=1)
def installed_version() -> str | None:
    try:
        return version('hermes-evolis')
    except PackageNotFoundError:
        return None
