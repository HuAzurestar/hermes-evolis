"""Read committed cohort observations without repairing indexes or opening payloads."""

import json
import re
import sqlite3
from collections import defaultdict
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Protocol, TypedDict, cast

from evolis.core.continuation_handoff import terminal_state
from evolis.core.run_store import RunStore
from evolis.ports.trajectory import RunHeader, TrajectoryEvent

from .index_activity import committed_index
from .trajectory import TOKEN_FIELDS, TrajectoryStore

__all__ = ['Observation', 'UsagePricing', 'observations']

# Aggregate by Run before joining experiment labels. A checkout, a skill and
# a model observation are not three independent attempts at the same Run.
_COUNTS = """
SELECT run_id,
       SUM(CASE WHEN kind='run.stalled_alert' OR
                (kind='friction_detected' AND friction_code IN ('F1','F2','F3','F4','F5','F6','F7')) THEN 1 ELSE 0 END),
       MAX(CASE WHEN track='evolis' AND kind='task.checkout' AND checkout_action='revise' THEN 1 ELSE 0 END),
       SUM(CASE WHEN track='evolis' AND kind IN ('run.interaction_result','run.clarify_result') THEN 1 ELSE 0 END)
FROM events WHERE run_id IS NOT NULL GROUP BY run_id
"""
_LABELS = """
SELECT DISTINCT run_id, fingerprints, workflow, task, prompt, skill, provider, model, agent_runtime, active_skills
FROM events WHERE run_id IS NOT NULL
"""
_USAGE = """
SELECT run_id, provider, model, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, reasoning_tokens
FROM events WHERE run_id IS NOT NULL AND track='agent' AND kind='llm.usage' ORDER BY offset
"""


class _Snapshot(TypedDict):
    definition: dict[str, str]
    created_at: str
    decisions: list[dict[str, str]]


class UsagePricing(Protocol):
    def usd(self, event: dict[str, object]) -> Decimal | None: ...


class _Reader(Protocol):
    def read(self, run_id: str) -> _Snapshot: ...


def _elapsed(started: str, ended: str | None) -> int | None:
    if not ended:
        return None
    start, end = (datetime.fromisoformat(t.replace('Z', '+00:00')) for t in (started, ended))
    if not start.tzinfo or not end.tzinfo or end < start:
        return None
    return (end - start) // timedelta(milliseconds=1)


def _duration(snapshot: _Snapshot, state: str | None, timestamps: dict[int, str]) -> int | None:
    if state is None or not snapshot.get('created_at'):
        return None
    target = {'completed': 'S', 'failed': 'F'}.get(state)
    decisions = snapshot['decisions']
    for revision in range(len(decisions), 0, -1):
        row = decisions[revision - 1]
        matches = row.get('to') == target and row.get('from') != target if target else row.get('kind') == 'run_cancel'
        if matches:
            return _elapsed(snapshot['created_at'], row.get('observed_at') or timestamps.get(revision))
    return None


def _identity(key: str, value: object) -> str:
    # Match trajectory_rsi's namespace and canonical encoding for opaque labels.
    encoded = json.dumps([key, value], ensure_ascii=True, sort_keys=True, separators=(',', ':'))
    return sha256(encoded.encode('ascii')).hexdigest()


@dataclass
class Observation:
    labels: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    attributed_models: set[str] = field(default_factory=set[str])
    timestamps: dict[int, str] = field(default_factory=dict[int, str])
    workflow: str = ''
    completed: bool = False
    duration_ms: int | None = None
    friction: int = 0
    revised: bool = False
    decisions: int = 0
    requirement: bool = False
    usage: int = 0
    priced: int = 0
    usd: Decimal = Decimal(0)
    tokens: dict[str, int | None] = field(default_factory=lambda: dict.fromkeys(TOKEN_FIELDS, 0))

    def label(self, key: str, value: str | None, provider: str | None = None) -> None:
        if not value or '[REDACTED]' in value:
            return
        digest = value.rsplit('@sha256:', 1)[-1]
        if key == 'model':
            # An unqualified header/event is a fallback, not a second exposure.
            # Keep distinct providers even when the model names coincide.
            fallback = _identity(key, [None, value])
            if provider:
                self.attributed_models.add(fallback)
                self.labels[key].discard(fallback)
                digest = _identity(key, [provider, value])
            elif fallback in self.attributed_models:
                return
            else:
                digest = fallback
        elif not re.fullmatch('[a-f0-9]{64}', digest):
            digest = _identity(key, value)
        self.labels[key].add(digest)

    def bill(self, tokens: dict[str, int | None], cost: Decimal | None) -> None:
        self.usage += 1
        if cost is not None:
            self.priced += 1
            self.usd += cost
        for key, total in self.tokens.items():
            count = tokens.get(key)
            self.tokens[key] = total + count if total is not None and count is not None else None


def _storage_uri(path: Path) -> str:
    # Even mode=ro may create sidecars on a closed WAL database. Never
    # ignore a live WAL: it can hold the only copy of committed events.
    wal, shm, journal = (Path(str(path) + suffix) for suffix in ('-wal', '-shm', '-journal'))
    if any(p.is_symlink() for p in (path, wal, shm, journal)):
        raise ValueError('Invalid trajectory path')
    options = '?mode=ro'
    with path.open('rb') as stream:
        wal_mode = stream.read(19)[18:] == b'\x02'
    if wal_mode and not wal.exists() and not shm.exists():
        options += '&immutable=1'
    elif wal_mode and not (wal.is_file() and shm.is_file()):
        raise ValueError('Incomplete WAL')
    return path.as_uri() + options


def _labels(db: sqlite3.Connection, runs: dict[str, Observation]) -> None:
    for run, raw, workflow, task, prompt, skill, provider, model, runtime, active in db.execute(_LABELS):
        row = runs[run]
        fp: dict[str, str] = json.loads(raw) if raw else {}
        row.label('guide', fp.get('guide') or fp.get('task_guide_fp'))
        for key, value in (('workflow', workflow), ('task', task), ('prompt', prompt), ('skill', skill)):
            row.label(key, fp.get(key) or value)
        row.label('model', fp.get('model') or model, provider)
        row.label('runtime', runtime)
        row.label('system_guide', fp.get('system_guide'))
        for label in json.loads(active or '[]'):
            row.label('skill', label)


def _legacy(db: sqlite3.Connection, runs: dict[str, Observation], pricing: UsagePricing | None) -> None:
    for run, count, revised, decisions in db.execute(_COUNTS):
        runs[run] = Observation(friction=count, revised=bool(revised), decisions=decisions)
    for run, revision, timestamp in db.execute(
        "SELECT run_id, revision, MIN(observed_at) FROM events WHERE track='evolis' AND run_id IS NOT NULL "
        "AND kind IN ('task.checkout','run.run_cancel') AND revision IS NOT NULL GROUP BY run_id, revision"
    ):
        runs[run].timestamps[revision] = timestamp
    _labels(db, runs)
    for run, provider, model, *counts in db.execute(_USAGE):
        tokens: dict[str, int | None] = dict(zip(TOKEN_FIELDS, counts, strict=True))
        event: dict[str, object] = {'provider': provider, 'model': model, 'usage': tokens}
        runs[run].bill(tokens, pricing.usd(event) if pricing else None)


def _header(row: Observation, header: RunHeader) -> None:
    vector = header.experiment_vector
    for key, fp in vector.fingerprints.items():
        if key not in ('model', 'runtime'):
            row.label('guide' if key == 'task_guide_fp' else key, fp)
    for key, ref in vector.asset_refs.items():
        if key not in vector.fingerprints and '@sha256:' in ref:
            row.label(key, ref)
    row.label('prompt', header.prompt_fp)
    if not row.labels.get('runtime'):
        row.label('runtime', vector.runtime)
    row.label('model', vector.model)


def _event(row: Observation, event: TrajectoryEvent) -> None:
    row.friction += event.event_type in ('friction_detected', 'run.stalled_alert')
    row.decisions += event.event_type == 'human_decision'
    row.label('runtime', event.host_runtime)
    row.label('model', event.model_id)
    if event.tokens is not None or event.cost is not None or event.event_type == 'llm.usage':
        tokens = {f'{k}_tokens': v for k, v in event.tokens.model_dump().items()} if event.tokens else {}
        row.bill(tokens, Decimal(str(event.cost.usd)) if event.cost else None)


def _v1(db: sqlite3.Connection, path: Path, runs: dict[str, Observation]) -> None:
    db.execute('ATTACH DATABASE ? AS v1', (_storage_uri(path),))
    db.execute('PRAGMA query_only=ON')
    db.execute('BEGIN')
    if not db.execute("SELECT 1 FROM v1.sqlite_master WHERE name='trajectory_run_headers'").fetchone():
        return
    headers = db.execute('SELECT run_id, header_json, requirement_snapshot_sha IS NOT NULL '
                         'FROM v1.trajectory_run_headers')
    for run, raw, requirement in headers:
        header = RunHeader.model_validate_json(raw)
        if header.run_id != run:
            raise ValueError('Mismatched trajectory header')
        row = runs.setdefault(run, Observation())
        row.requirement = bool(requirement)
        _header(row, header)
    for run, raw in db.execute('SELECT run_id, event_json FROM v1.trajectory_events ORDER BY event_id'):
        event = TrajectoryEvent.model_validate_json(raw)
        if event.run_id != run:
            raise ValueError('Mismatched trajectory event')
        _event(runs[run], event)


def observations(root: Path, pricing: UsagePricing | None) -> Iterator[Observation]:
    """Read independent committed snapshots of the RSI index and v1 store.

    Imported trajectories without a canonical Run have no trustworthy workflow
    or completion state. Leave the workflow empty rather than guessing from a Task.
    """
    root = root.expanduser().resolve()
    storage = root / 'evolis' / 'storage.sqlite3'
    runs: dict[str, Observation] = {}
    with committed_index(TrajectoryStore(root)) as db:
        if db is not None:
            _legacy(db, runs, pricing)
    if storage.is_file():
        # A private in-memory main database keeps the read-only v1 attachment
        # independent of the legacy recorder, without creating a scratch file.
        with closing(sqlite3.Connection(':memory:', uri=True)) as reader:
            _v1(reader, storage, runs)
    store = cast(_Reader, RunStore(root))
    for run_id, row in sorted(runs.items()):
        if re.fullmatch('[a-f0-9]{32}', run_id):
            try:
                snapshot = store.read(run_id)
            except FileNotFoundError:
                pass
            else:
                state = terminal_state(snapshot)
                row.workflow = snapshot['definition']['id']
                row.completed = state == 'completed'
                row.duration_ms = _duration(snapshot, state, row.timestamps)
        yield row
