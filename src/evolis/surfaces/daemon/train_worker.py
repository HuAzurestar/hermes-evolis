"""Run at most one speculative tail pack without holding up the daemon."""

import asyncio
import logging
import sqlite3
from pathlib import Path
from threading import Event, Thread

from evolis.storage.database import Database
from evolis.storage.train_queue import QueueStorage
from evolis.workflows.merge_train.fleet import Fleet, QueueSnapshot
from evolis.workflows.merge_train.pack_service import pack_local

__all__ = ['prepack_loop']

_LOG = logging.getLogger(__name__)
_INTERVAL = 5


def _selection(snapshot: QueueSnapshot) -> tuple[str, ...]:
    if snapshot.state.paused:
        return ()
    nodes = {node.run_id: node for node in snapshot.state.nodes}
    for batch in snapshot.plan.batches[1:]:
        if len(batch) > 1 and all(parent in batch or nodes[parent].status == 'landed'
                                  for run in batch for parent in nodes[run].after):
            return batch
    return ()


def _pack(root: Path, fleet: Fleet, revision: int, batch: tuple[str, ...], done: Event) -> None:
    try:
        pack_local(root, fleet, revision, batch, background=True)
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        _LOG.warning('Speculative train pack could not finish (queue revision %s)', revision)
    finally:
        done.set()


async def prepack_loop(root: Path) -> None:
    fleet = Fleet(QueueStorage(Database.for_profile(root), 'develop'))
    last: tuple[int, tuple[str, ...]] | None = None
    done = Event()
    done.set()
    while True:
        if done.is_set():
            try:
                view = await asyncio.to_thread(fleet.read)
                batch = _selection(view)
            except (OSError, ValueError, sqlite3.Error):
                _LOG.warning('Could not read the speculative train queue')
            else:
                if batch and (view.revision, batch) != last:
                    last = view.revision, batch
                    done.clear()
                    Thread(target=_pack, args=(root, fleet, *last, done), daemon=True, name='train-prepack').start()
        await asyncio.sleep(_INTERVAL)
