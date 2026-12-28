"""Reconcile one native target, giving an in-flight automatic batch priority."""

import asyncio
import logging
import sqlite3
from contextlib import suppress
from pathlib import Path
from threading import Thread
from time import time

from evolis.gateway.train_wake import listen_train
from evolis.storage.database import Database
from evolis.storage.train_dispatch import DispatchIndex
from evolis.storage.train_queue import QueueStorage
from evolis.train import intake
from evolis.train.graph import project
from evolis.workflows.merge_train.dispatch import (
    LandingBlocked,
    check_batch,
    live_train_base,
    register_source,
    requires_native_pack,
)
from evolis.workflows.merge_train.fleet import Fleet, QueueChanged, QueueSnapshot
from evolis.workflows.merge_train.pack_service import pack_local

from .train_auto import advance_train
from .train_schedule import Schedule, approval_deadline

__all__ = ['TailRecheck', 'prepack_loop']

_LOG = logging.getLogger(__name__)
_RETRY = 15
_Job = tuple[int, tuple[str, ...], str]


async def _pack(root: Path, fleet: Fleet, job: _Job) -> bool:
    revision, batch, _ = job
    loop = asyncio.get_running_loop()
    done = loop.create_future()

    def run() -> None:
        success = False
        try:
            pack_local(root, fleet, revision, batch, background=True)
            success = True
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            _LOG.warning('Speculative train pack could not finish (queue revision %s)', revision)
        finally:
            with suppress(RuntimeError):  # Daemon stopped during packing.
                loop.call_soon_threadsafe(finish, success)

    def finish(success: bool) -> None:
        if not done.done():
            done.set_result(success)

    Thread(target=run, daemon=True, name='train-prepack').start()
    return await done


def _job(root: Path, fleet: Fleet, snapshot: QueueSnapshot, *, dispatch=None) -> tuple[tuple[str, ...], str]:
    if not snapshot.state.paused:
        row = dispatch if dispatch is not None else DispatchIndex(fleet.storage.database).last_dispatch('develop')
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


class TailRecheck:
    """Recheck admission after the front moves develop. Never grant CI or dispatch authority."""

    def __init__(self):
        self.checked: tuple[str, int, str] | None = None

    def inspect(self, root: Path, fleet: Fleet, view: QueueSnapshot, front: dict) -> None:
        if (front.get('phase') != 'completed' or not front.get('promotion_run_id') or view.state.paused
                or not view.plan.batches or front['queue_revision'] != view.revision):
            return
        state = fleet.storage.snapshot()
        operation = state.get('previous_tail_operation_id')
        if not operation or state['dispatch'] != front or state['tail_holder']:
            return
        if self.checked and self.checked[:2] == (operation, state['revision']):
            return
        record = fleet.storage.read(identity='train-selection:' + operation) or {}
        saved = record.get('selection', {})
        tail = saved.get('tail', {})
        if (saved.get('operation_id') != operation or saved.get('ordered_source_run_ids') != list(view.plan.batches[0])
                or any(tail.get(k) != front.get(k) for k in ('promotion_run_id', 'pack_id', 'base_sha'))):
            return
        fresh = self.validate(root, view, state, saved)
        if fleet.storage.snapshot()['revision'] != state['revision']:
            raise QueueChanged('Tail changed during automatic admission check')
        self.checked = operation, state['revision'], fresh
        _LOG.info('Tail %s revalidated at %s; fresh native Pack and approval required', operation, fresh)

    @staticmethod
    def validate(root: Path, view: QueueSnapshot, state: dict, saved: dict) -> str:
        index = {n.run_id: n for n in view.state.nodes if not n.placeholder}
        nodes = tuple(index[key] for key in view.plan.batches[0])
        rows = project(state['board']['nodes'], index, None, paused=False)
        cars = saved['cars']
        if any((car['source_run_id'], car['head_sha'], car['fixed_tag']) !=
               (node.run_id, node.pinned_car().head, node.pinned_car().fixed_tag)
               for car, node in zip(cars, nodes, strict=True)):
            raise LandingBlocked('Tail pins changed')
        result = intake.verify_sources(root, cars, rows, nodes)
        if any(result[k] != saved[k] for k in ('deliveries', 'workflow_digest')):
            raise LandingBlocked('Tail delivery or workflow changed')
        return result['base_sha']


def _decide(root: Path, fleet: Fleet, last: _Job | None,
            tail: TailRecheck | None = None) -> tuple[_Job | None, set[str], float | None]:
    # Never let speculative legacy rebuilds delay receipt recovery or change an owned queue revision.
    owner = fleet.storage.read(identity='train-auto:develop')
    if owner and owner['active']:
        linked = {owner[k] for k in ('promotion_run_id', 'pack_run_id') if owner.get(k)}
        return None, linked, approval_deadline(root, linked) if linked else None
    view = _refresh(root, fleet)
    row = {}
    linked = {n.run_id for n in view.state.nodes if n.status == 'pending' and not n.placeholder}
    if not view.state.paused:
        row = DispatchIndex(fleet.storage.database).last_dispatch('develop') or {}
        linked.update(row[k] for k in ('promotion_run_id', 'pack_run_id') if row.get(k))
    if tail is not None:
        try:
            tail.inspect(root, fleet, view, row)
        except (KeyError, TypeError, AttributeError) as exc:
            raise LandingBlocked('Incomplete tail evidence') from exc
    batch, base = _job(root, fleet, view, dispatch=row)
    deadline = approval_deadline(root, linked) if linked else None
    if batch and (view.revision, batch, base) != last:
        by_id = {node.run_id: node for node in view.state.nodes}
        checked = check_batch(root, tuple(by_id[key] for key in batch))
        if (not base or checked == base) and fleet.read().revision == view.revision:
            return (view.revision, batch, base), linked, deadline
    return None, linked, deadline


async def prepack_loop(root: Path) -> None:
    fleet = Fleet(QueueStorage(Database.for_profile(root), 'develop'))
    last: _Job | None = None
    schedule = Schedule()
    tail = TailRecheck()
    with listen_train(fleet.storage.database.path.parent, schedule.receive):
        while True:
            try:
                job, schedule.watched, schedule.deadline = await asyncio.to_thread(_decide, root, fleet, last, tail)
                if job:
                    if await _pack(root, fleet, job):
                        last = job
                    else:
                        schedule.deadline = min(schedule.deadline or float('inf'), time() + _RETRY)
                else:
                    await asyncio.to_thread(advance_train, root, fleet, schedule.watched)
            except LandingBlocked:
                _LOG.warning('Speculative batch held for source or target reconciliation')
            except (OSError, RuntimeError, ValueError, KeyError, IndexError, TypeError, sqlite3.Error):
                _LOG.warning('Could not read the speculative train queue')
                schedule.deadline = time() + _RETRY
            await asyncio.sleep(0)
            await schedule.wait()
