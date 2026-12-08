"""Profile-scoped SSE hints; clients refetch the authoritative resources."""

import asyncio
from collections.abc import Set
from dataclasses import dataclass

from fastapi.concurrency import run_in_threadpool
from starlette.responses import StreamingResponse

from evolis.contracts.dashboard import Invalidation
from evolis.core.trajectory.index_activity import IndexPosition, index_activity
from evolis.core.trajectory.trajectory import TrajectoryStore
from evolis.surfaces.dashboard.dashboard_config import DashboardConfigStatus

from .read_system import config_status

__all__ = ['invalidation_stream']

_POLL_SECONDS = 2


@dataclass
class _Watermark:
    revisions: dict[str, int]
    trajectory_position: IndexPosition | None
    activity: Set[str]
    config: DashboardConfigStatus | None


def _snapshot(views, dashboard: object, previous: _Watermark | None = None) -> _Watermark:
    revisions = {run['run_id']: run['revision'] for run in views.queries.store.list_runs()}
    store = TrajectoryStore(views.queries.root)
    position, activity = index_activity(store.index, revisions.keys(),
                                        previous.trajectory_position if previous else None, initial=previous is None)
    return _Watermark(revisions, position, activity, config_status(views, dashboard))


def _hint(resource, run_id=None) -> str:
    data = Invalidation(resource=resource, run_id=run_id).model_dump_json()
    return f'event: invalidate\ndata: {data}\n\n'


def _changes(previous: _Watermark, current: _Watermark):
    if previous.config != current.config:
        yield _hint('system')
    if previous.revisions != current.revisions:
        yield _hint('runs')
    if previous.revisions != current.revisions or current.activity:
        yield _hint('insights')
    for run_id, revision in current.revisions.items():
        if previous.revisions.get(run_id) != revision:
            yield _hint('run', run_id)
        if run_id in current.activity:
            yield _hint('trajectory', run_id)


async def invalidation_stream(views, dashboard: object, shutdown: asyncio.Event) -> StreamingResponse:
    initial = await run_in_threadpool(_snapshot, views, dashboard)

    async def events():
        previous = initial
        yield ': connected\n\n'
        polls = 0
        while not shutdown.is_set():
            try:
                await asyncio.wait_for(shutdown.wait(), timeout=_POLL_SECONDS)
                return
            except asyncio.TimeoutError:
                if shutdown.is_set():
                    return
            current = await run_in_threadpool(_snapshot, views, dashboard, previous)
            for hint in _changes(previous, current):
                yield hint
            previous = current
            polls += 1
            if polls % 7 == 0:
                yield ': heartbeat\n\n'

    return StreamingResponse(events(), media_type='text/event-stream', headers={'X-Accel-Buffering': 'no'})
