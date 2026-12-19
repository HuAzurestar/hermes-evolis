"""Non-repairing reads from the committed trajectory index."""

import sqlite3
from collections import Counter, OrderedDict
from collections.abc import Generator, Set
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import cast

from .trajectory import INDEX_VERSION, TrajectoryStore
from .tree_index import TreeEntry, tree_page

__all__ = ['IndexPosition', 'business_observed_at', 'committed_index', 'health_groups', 'index_activity',
           'run_observations', 'run_tree']

IndexPosition = tuple[int, str]
_HealthKey = tuple[Path, str, str]
_HealthFact = str | int | None
_HealthCounts = Counter[tuple[_HealthFact, ...]]
_HEALTH_FIELDS = ('run_id', 'model', 'agent_runtime', 'track', 'kind', 'outcome', 'checkout_action', 'error_kind',
                  'error_class', 'friction_code', 'subtype', 'diagnostic_task', 'diagnostic_revision')
_HEALTH_CACHE: OrderedDict[_HealthKey, tuple[IndexPosition, _HealthCounts]] = OrderedDict()
_HEALTH_CACHE_LOCK = Lock()
_MAX_HEALTH_WINDOWS = 8
_MAX_HEALTH_GROUPS = 8192

_RUN_ROWS = '''
    SELECT event_id, observed_at, track, kind, task, outcome, provider, model, tool, duration_ms,
           input_tokens, output_tokens, session_id, turn_id
    FROM events
    WHERE run_id = ? AND (observed_at, event_id) > (?, ?)
        AND track IN ('agent', 'evolis') AND length(event_id) = 32 AND event_id NOT GLOB '*[^a-f0-9]*'
    ORDER BY observed_at, event_id LIMIT ?
'''
_HEALTH_GROUPS = '''
    WITH observations AS (
        SELECT run_id, model, agent_runtime, track, kind, outcome, checkout_action, error_kind, error_class,
               friction_code, subtype,
               CASE WHEN kind IN ('run.stalled_alert', 'friction_detected') THEN task END AS diagnostic_task,
               CASE WHEN kind IN ('run.stalled_alert', 'friction_detected') THEN revision END AS diagnostic_revision
        FROM events
        -- Prioritize seeking by offset over scanning an entire time window after each append.
        WHERE offset > ? AND run_id IS NOT NULL AND +observed_at >= ? AND +observed_at < ?
    )
    SELECT *, COUNT(*) AS occurrences FROM observations
    GROUP BY run_id, model, agent_runtime, track, kind, outcome, checkout_action, error_kind, error_class,
             friction_code, subtype, diagnostic_task, diagnostic_revision
'''


@contextmanager
def _read_index(index: Path, versions: tuple[int, ...]) -> Generator[sqlite3.Connection | None, None, None]:
    if not index.is_file():
        yield None
        return
    with closing(sqlite3.connect(f'{index.absolute().as_uri()}?mode=ro', uri=True)) as db:
        db.execute('BEGIN')  # The anchor and rows must describe the same commit.
        version, = db.execute('PRAGMA user_version').fetchone()
        yield db if version in versions else None


@contextmanager
def committed_index(store: TrajectoryStore) -> Generator[sqlite3.Connection | None, None, None]:
    """Keep multi-query reports on a single published index revision."""
    with _read_index(store.index, (INDEX_VERSION,)) as db:
        if db is not None:
            db.execute('PRAGMA query_only=ON')
        elif store.index.exists() or store.has_history():
            raise OSError('Trajectory index unavailable')
        yield db


def _event_anchor(db: sqlite3.Connection, run_id: str, cursor: str | None) -> tuple[str, str]:
    if cursor is None:
        return '', ''
    row = db.execute('SELECT observed_at FROM events WHERE event_id = ? AND run_id = ?', (cursor, run_id)).fetchone()
    if row is None:
        raise ValueError('Cursor no longer identifies an item')
    return cast(str, row[0]), cursor


def run_observations(
    store: TrajectoryStore, run_id: str, *, cursor: str | None = None, limit: int = -1,
) -> list[sqlite3.Row]:
    """Return Run-scoped envelopes, optionally bounded by an exact-event cursor."""
    with _read_index(store.index, (2, INDEX_VERSION)) as db:
        if db is None:
            if store.has_history():
                raise OSError('Trajectory index unavailable')
            if cursor is not None:
                raise ValueError('Cursor no longer identifies an item')
            return []
        anchor = _event_anchor(db, run_id, cursor)
        db.row_factory = sqlite3.Row
        return cast(list[sqlite3.Row], db.execute(_RUN_ROWS, (run_id, *anchor, limit)).fetchall())


def run_tree(store: TrajectoryStore, run_id: str, *, cursor: str | None, limit: int) -> list[TreeEntry]:
    """Page through the committed tree, including children of a cursor's root."""
    with _read_index(store.index, (INDEX_VERSION,)) as db:
        if db is not None:
            return tree_page(db, run_id, cursor, limit)
        if store.has_history():
            raise OSError('Trajectory tree index unavailable')
        if cursor is not None:
            raise ValueError('Cursor no longer identifies an item')
        return []


def _position(db: sqlite3.Connection) -> IndexPosition | None:
    return cast('IndexPosition | None', db.execute(
        'SELECT offset, event_id FROM events ORDER BY offset DESC LIMIT 1',
    ).fetchone())


def _contains_position(db: sqlite3.Connection, position: IndexPosition) -> bool:
    return db.execute('SELECT event_id FROM events WHERE offset = ?', (position[0],)).fetchone() == (position[1],)


def _health_counts(db: sqlite3.Connection, key: _HealthKey, position: IndexPosition) -> _HealthCounts:
    with _HEALTH_CACHE_LOCK:
        cached = _HEALTH_CACHE.get(key)
        if cached is not None:
            _HEALTH_CACHE.move_to_end(key)
    if cached is not None and cached[0] == position:
        return cached[1]
    start_offset, counts = -1, Counter[tuple[_HealthFact, ...]]()
    if cached is not None and _contains_position(db, cached[0]):
        start_offset, counts = cached[0][0], cached[1].copy()
    for row in db.execute(_HEALTH_GROUPS, (start_offset, key[1], key[2])):
        counts[cast(tuple[_HealthFact, ...], row[:-1])] += cast(int, row[-1])
    if len(counts) <= _MAX_HEALTH_GROUPS:
        with _HEALTH_CACHE_LOCK:
            _HEALTH_CACHE[key] = position, counts
            _HEALTH_CACHE.move_to_end(key)
            if len(_HEALTH_CACHE) > _MAX_HEALTH_WINDOWS:
                _HEALTH_CACHE.popitem(last=False)
    return counts


def health_groups(
    store: TrajectoryStore, *, since: datetime | None, until: datetime | None,
) -> list[dict[str, _HealthFact]]:
    """Aggregate matching observations without resolving log or blob payloads."""
    start = since.astimezone(timezone.utc).isoformat(timespec='microseconds') if since is not None else ''
    stop = until.astimezone(timezone.utc).isoformat(timespec='microseconds') if until is not None else '~'
    with _read_index(store.index, (INDEX_VERSION,)) as db:
        if db is None:
            if store.has_history():
                raise OSError('Trajectory health index unavailable')
            return []
        position = _position(db)
        if position is None:
            return []
        counts = _health_counts(db, (store.index.resolve(), start, stop), position)
        return [dict(zip(_HEALTH_FIELDS, fact, strict=True)) | {'occurrences': count} for fact, count in counts.items()]


def business_observed_at(store: TrajectoryStore, run_id: str, kind: str, revision: int) -> str | None:
    """Return the recorded time only for an exact committed business observation."""
    with _read_index(store.index, (INDEX_VERSION,)) as db:
        if db is None:
            return None
        row = db.execute(
            "SELECT observed_at FROM events WHERE run_id = ? AND track = 'evolis' AND kind = ? AND revision = ? "
            'ORDER BY offset LIMIT 1', (run_id, kind, revision),
        ).fetchone()
        return cast(str, row[0]) if row is not None else None


def _activity(
    db: sqlite3.Connection, previous: IndexPosition | None, visible: Set[str], *, initial: bool,
) -> tuple[IndexPosition | None, Set[str]]:
    current = _position(db)
    if initial or current == previous:
        return current, frozenset()
    if previous is None or current is None:
        return current, visible
    if not _contains_position(db, previous):
        # A rebuild or rotation replaced our position. Notify without replaying history.
        return current, visible
    rows = db.execute('SELECT DISTINCT run_id FROM events WHERE offset > ? AND run_id IS NOT NULL', (previous[0],))
    return current, visible & {cast(str, row[0]) for row in rows}


def index_activity(
    index: Path, visible: Set[str], previous: IndexPosition | None = None, *, initial: bool = False,
) -> tuple[IndexPosition | None, Set[str]]:
    """Read the newest offset and changed visible Runs without opening the log."""
    with _read_index(index, (2, INDEX_VERSION)) as db:
        if db is None:
            return None, visible if previous is not None else frozenset()
        return _activity(db, previous, visible, initial=initial)
