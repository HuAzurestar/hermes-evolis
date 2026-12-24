"""One dirty bit per owned target. Timers and publications are hints, not authority."""

import asyncio
import time
from pathlib import Path

from evolis.core.run_store import RunStore
from evolis.surfaces.dashboard.dashboard_clarify import pending_clarify

__all__ = ['Schedule', 'approval_deadline']

RECONCILE_SECONDS = 120
_COALESCE = 0.01


def approval_deadline(root: Path, watched: set[str]) -> float | None:
    """Read only live linked Runs, outside the event loop. Never adjudicate an expiry."""
    store = RunStore(root)
    deadlines = []
    now = time.time()
    for key in watched:
        try:
            pending = pending_clarify(store.read(key))
            if pending and pending[1]:
                expires = (pending[1].get('authorization') or {}).get('expires')
                if type(expires) in (int, float) and now < expires < float('inf'):
                    deadlines.append(expires)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return min(deadlines, default=None)


class Schedule:
    def __init__(self) -> None:
        self.dirty = asyncio.Event()
        self.watched: set[str] | None = None
        self.reconcile = time.monotonic() + RECONCILE_SECONDS
        self.deadline: float | None = None

    def receive(self, key: str = '') -> None:
        if not key or self.watched is None or key in self.watched:
            self.dirty.set()

    async def wait(self) -> None:
        delay = self.reconcile - time.monotonic()
        if self.deadline is not None:
            delay = min(delay, self.deadline - time.time())
        try:
            await asyncio.wait_for(self.dirty.wait(), max(0.0, delay))
        except asyncio.TimeoutError:
            pass
        else:
            # A bounded window, not sliding debounce: bursts cannot starve the timer.
            await asyncio.sleep(_COALESCE)
        if self.reconcile <= time.monotonic():
            self.reconcile = time.monotonic() + RECONCILE_SECONDS
        self.dirty.clear()
        self.deadline = None
        # Until the new watch set is known even a newly added Run can dirty us.
        self.watched = None
