"""Profile-scoped SSE hints; clients refetch the authoritative resources."""

import asyncio
from collections import Counter
from dataclasses import dataclass

from fastapi.concurrency import run_in_threadpool
from starlette.responses import StreamingResponse

from evolis.contracts.dashboard import Invalidation
from evolis.core.trajectory.trajectory import TrajectoryStore
from evolis.surfaces.dashboard.dashboard_config import DashboardConfigStatus

from .read_system import config_status

__all__ = ['invalidation_stream']

_POLL_SECONDS = 2


@dataclass
class _Watermark:
    revisions: dict[str, int]
    trajectory_stamp: tuple[int, int] | None
    activity: Counter[str]
    config: DashboardConfigStatus | None


def _snapshot(views, dashboard: object, previous: _Watermark | None = None) -> _Watermark:
    revisions = {run['run_id']: run['revision'] for run in views.queries.store.list_runs()}
    store = TrajectoryStore(views.queries.root)
    try:
        stat = store.log.stat()
        stamp = stat.st_mtime_ns, stat.st_size
    except FileNotFoundError:
        stamp = None
    if previous is not None and previous.trajectory_stamp == stamp and previous.revisions.keys() == revisions.keys():
        activity = previous.activity
    else:
        activity = Counter(row['run_id'] for row in store.published_events() if row.get('run_id') in revisions)
    return _Watermark(revisions, stamp, activity, config_status(views, dashboard))


def _hint(resource, run_id=None) -> str:
    data = Invalidation(resource=resource, run_id=run_id).model_dump_json()
    return f'event: invalidate\ndata: {data}\n\n'


def _changes(previous: _Watermark, current: _Watermark):
    if previous.config != current.config:
        yield _hint('system')
    if previous.revisions != current.revisions:
        yield _hint('runs')
    if previous.revisions != current.revisions or previous.activity != current.activity:
        yield _hint('insights')
    for run_id, revision in current.revisions.items():
        if previous.revisions.get(run_id) != revision:
            yield _hint('run', run_id)
        if previous.activity[run_id] != current.activity[run_id]:
            yield _hint('trajectory', run_id)


async def invalidation_stream(views, dashboard: object) -> StreamingResponse:
    initial = await run_in_threadpool(_snapshot, views, dashboard)

    async def events():
        previous = initial
        yield ': connected\n\n'
        polls = 0
        while True:
            await asyncio.sleep(_POLL_SECONDS)
            current = await run_in_threadpool(_snapshot, views, dashboard, previous)
            for hint in _changes(previous, current):
                yield hint
            previous = current
            polls += 1
            if polls % 7 == 0:
                yield ': heartbeat\n\n'

    return StreamingResponse(events(), media_type='text/event-stream', headers={'X-Accel-Buffering': 'no'})
