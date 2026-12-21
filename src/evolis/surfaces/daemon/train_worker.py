"""Admit completed cars and refresh only a previously reserved single car."""

import asyncio
import logging
import sqlite3
from pathlib import Path
from threading import Event, Thread

from evolis.storage.database import Database
from evolis.storage.train_dispatch import DispatchIndex
from evolis.storage.train_queue import QueueStorage
from evolis.workflows.merge_train.dispatch import (
    LandingBlocked,
    check_batch,
    live_train_base,
    register_source,
    requires_native_pack,
)
from evolis.workflows.merge_train.fleet import Fleet, QueueChanged, QueueSnapshot
from evolis.workflows.merge_train.pack_service import pack_local

__all__ = ['prepack_loop']

_LOG = logging.getLogger(__name__)
_INTERVAL = 5


def _pack(root: Path, fleet: Fleet, revision: int, batch: tuple[str, ...], done: Event) -> None:
    try:
        pack_local(root, fleet, revision, batch, background=True)
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        _LOG.warning('Speculative train pack could not finish (queue revision %s)', revision)
    finally:
        done.set()


def _job(root: Path, fleet: Fleet, snapshot: QueueSnapshot) -> tuple[tuple[str, ...], str]:
    if not snapshot.state.paused:
        row = DispatchIndex(fleet.storage.database).last_dispatch('develop')
        if row and row['phase'] in {'pending_promotion', 'released'} and not row.get('rollback'):
            if requires_native_pack(row):
                return (), ''
            selected = (row['sources'][0]['run_id'],)
            if selected == snapshot.plan.ready[:1]:
                base = live_train_base(root, selected)
                if base != row['base_sha'] or row['phase'] == 'released':
                    return selected, base
    return (), ''


def _refresh(root: Path, fleet: Fleet) -> QueueSnapshot:
    snapshot = fleet.read()
    if snapshot.state.paused:
        return snapshot
    for node in snapshot.state.nodes:
        if node.status != 'pending' or node.placeholder or node.run_id in snapshot.deferred:
            continue
        try:
            pinned = register_source(root, 'develop', node.run_id)
            if pinned.status == 'completed':
                snapshot = fleet.complete(snapshot.revision, node.run_id, car=pinned.pinned_car())
        except LandingBlocked:
            # A stale or already landed source must not starve later admissions.
            continue
        except QueueChanged:
            return fleet.read()
        except (OSError, ValueError):
            _LOG.debug('Train source has no verifiable completion yet: %s', node.run_id)
    return snapshot


async def prepack_loop(root: Path) -> None:
    fleet = Fleet(QueueStorage(Database.for_profile(root), 'develop'))
    last: tuple[int, tuple[str, ...], str] | None = None
    done = Event()
    done.set()
    while True:
        if done.is_set():
            try:
                view = await asyncio.to_thread(_refresh, root, fleet)
                batch, base = await asyncio.to_thread(_job, root, fleet, view)
                if batch and (view.revision, batch, base) != last:
                    by_id = {node.run_id: node for node in view.state.nodes}
                    checked = await asyncio.to_thread(check_batch, root, tuple(by_id[key] for key in batch))
                    if (base and checked != base) or (await asyncio.to_thread(fleet.read)).revision != view.revision:
                        batch = ()
            except LandingBlocked:
                _LOG.warning('Speculative batch held for source or target reconciliation')
            except (OSError, RuntimeError, ValueError, sqlite3.Error):
                _LOG.warning('Could not read the speculative train queue')
            else:
                if batch and (view.revision, batch, base) != last:
                    last = view.revision, batch, base
                    done.clear()
                    Thread(target=_pack, args=(root, fleet, view.revision, batch, done),
                           daemon=True, name='train-prepack').start()
        await asyncio.sleep(_INTERVAL)
