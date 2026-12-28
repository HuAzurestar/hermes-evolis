"""Cross-train handoff and daemon recovery with disposable profile databases."""

import asyncio
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import IsolatedAsyncioTestCase, TestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

from pydantic import RootModel

from evolis.contracts.train_fleet import FleetCommand
from evolis.gateway.train_wake import notify_train
from evolis.storage.database import Database
from evolis.storage.train_dispatch import DispatchIndex, QueueChanged
from evolis.storage.train_events import notify_run_published
from evolis.storage.train_fleet import FleetStore
from evolis.storage.train_queue import QueueStorage
from evolis.surfaces.daemon import train_worker
from evolis.surfaces.daemon.train_schedule import Schedule
from evolis.workflows.merge_train.fleet import Fleet
from evolis.workflows.merge_train.fleet_control import apply_change
from evolis.workflows.merge_train.planning import Car
from evolis.workflows.merge_train.queue import RunNode

__all__: list[str] = []


def _equal(actual, expected):
    if actual != expected:
        raise AssertionError(f'Expected {expected!r}, got {actual!r}')


@contextmanager
def _reject(error, message=''):
    try:
        yield
    except error as exc:
        if message:
            _equal(str(exc), message)
    else:
        raise AssertionError(f'Expected {error.__name__} {message}')


def _command(action, prior=None, **fields):
    data = dict(action=action, idempotency_key=str(uuid4()), expected_revision=0, **fields)
    if prior:
        data.update(train_id=prior['train_id'], expected_revision=prior['revision'])
    return RootModel[FleetCommand].model_validate(data).root


def _completed(key, _version):
    suffix = key[-3:]
    car = Car('release-20261209000000-' + suffix, key[0] * 40, fixed_tag='0.3.68.20261209000000.' + suffix)
    return RunNode(key, car, status='completed')


class FleetRecoveryTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

    def store(self):
        return FleetStore(Database.for_profile(self.root))

    def send(self, command, resolve=_completed):
        return apply_change(self.store(), command, 'test', resolve)

    def running(self, key):
        draft = self.send(_command('create', name=key, target='develop'))
        loaded = self.send(_command('add', draft, run_id=key * 32, version='a' * 64))
        return self.send(_command('resume', loaded))

    def test_lost_replies_replayed_after_handoff_do_not_reclaim_or_free_the_slot(self):
        first, second = self.running('a'), self.running('b')
        reserve = _command('reserve', first)
        held = self.send(reserve)
        release = _command('release', held, reservation=held['operation_id'])
        freed = self.send(release)
        successor = self.send(_command('reserve', second))
        before = self.store().overview(10)
        with patch('evolis.storage.train_events.notify_train') as wake:
            _equal(self.send(reserve), held)
            _equal(self.send(release), freed)
            with _reject(QueueChanged, 'target_reserved'):
                self.send(_command('reserve', freed))
            wake.assert_not_called()
        rows, history = self.store().overview(10)
        _equal((rows, history), before)
        _equal([row.reservation for row in rows if row.reservation], [successor['operation_id']])
        _equal([event['action'] for event in history[first['train_id']]], ['release', 'reserve', 'resume'])
        _equal([event['action'] for event in history[second['train_id']]], ['reserve', 'resume'])

    def test_failed_release_rolls_back_lock_receipt_and_wake_then_same_key_can_retry(self):
        first, second = self.running('a'), self.running('b')
        held = self.send(_command('reserve', first))
        release = _command('release', held, reservation=held['operation_id'])
        takeover = _command('reserve', second)
        before = self.store().overview(10)
        with patch('evolis.storage.train_events.notify_train') as wake:
            with (
                patch('evolis.storage.train_fleet.append_audit', side_effect=sqlite3.OperationalError('full')),
                _reject(sqlite3.OperationalError, 'full'),
            ):
                self.send(release)
            with _reject(QueueChanged, 'target_reserved'):
                self.send(takeover)
            _equal(self.store().overview(10), before)
            wake.assert_not_called()
            _equal(self.send(release)['revision'], held['revision'] + 1)
            wake.assert_called_once()
        _equal(self.send(takeover)['operation_id'], takeover.idempotency_key)

    def test_same_key_different_trains_racing_after_resolution_commit_only_one_source(self):
        drafts = [self.send(_command('create', name=k, target='develop')) for k in 'ab']
        commands = [_command('add', draft, run_id=key * 32, version='a' * 64)
                    for draft, key in zip(drafts, 'ab', strict=True)]
        commands[1] = commands[1].model_copy(update={'idempotency_key': commands[0].idempotency_key})
        barrier = Barrier(2)

        def resolve(key, version):
            barrier.wait(timeout=5)
            return _completed(key, version)

        def submit(command):
            try:
                return self.send(command, resolve)
            except QueueChanged as exc:
                return str(exc)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit, commands))
        _equal(results.count('idempotency_conflict'), 1)
        loser = results.index('idempotency_conflict')
        winner = 1 - loser
        _equal(self.send(commands[winner], self.fail), results[winner])
        revisions = {row.train_id: row.revision for row in self.store().rows()}
        _equal(revisions[commands[loser].train_id], 1)
        _equal(revisions[commands[winner].train_id], 2)

    def test_pause_during_source_lookup_invalidates_only_that_train(self):
        first, second = self.running('a'), self.running('b')
        add = _command('add', first, run_id='c' * 32, version='c' * 64)

        def resolve(key, version):
            self.send(_command('pause', first, reason='maintenance'))
            self.send(_command('reserve', second))
            return _completed(key, version)

        with _reject(QueueChanged, 'stale_revision'):
            self.send(add, resolve)
        rows = {row.train_id: row for row in self.store().rows()}
        _equal(rows[first['train_id']].revision, first['revision'] + 1)
        if not rows[second['train_id']].reservation:
            self.fail('Peer train lost its reservation')


@skipUnless(os.name == 'posix', 'Unix daemon')
class WorkerRecoveryTests(IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        db = Database.for_profile(self.root)
        self.fleet = Fleet(QueueStorage(db, 'develop'))
        self.index = DispatchIndex(db)
        self.idle = asyncio.Queue()

    def released_single(self):
        key = 'a' * 32
        self.fleet.add(0, _completed(key, ''))
        pack_id = 'b' * 32
        self.index.record_pack(pack_id, dict(pack_id=pack_id, target='develop', queue_revision=1,
                                             base_sha='c' * 40, sources=[{'run_id': key}]))
        manifest = self.index.pack(pack_id)
        if not manifest:
            self.fail('Missing pack')
        self.index.dispatch('develop', 1, manifest)
        self.index.release_unbound('develop', pack_id, 1)

    async def decision(self):
        return await asyncio.wait_for(self.idle.get(), 5)

    async def start(self):
        idle = self.idle

        class ObservedSchedule(Schedule):
            async def wait(self):
                idle.put_nowait((self.watched, self.deadline))
                await super().wait()

        with patch.object(train_worker, 'Schedule', ObservedSchedule):
            worker = asyncio.create_task(train_worker.prepack_loop(self.root))
            self.addAsyncCleanup(self.stop, worker)
            return worker, await self.decision()

    async def stop(self, worker):
        worker.cancel()
        with _reject(asyncio.CancelledError):
            await worker

    async def test_pack_failure_retries_once_then_only_new_base_rebuilds(self):
        self.released_single()
        with (
            patch.object(train_worker, '_RETRY', 0.05),
            patch.object(train_worker, 'live_train_base', return_value='d' * 40) as base,
            patch.object(train_worker, 'check_batch', return_value='d' * 40) as check,
            patch.object(train_worker, 'pack_local', side_effect=[OSError('busy'), None, None]) as pack,
        ):
            with self.assertLogs(train_worker.__name__, level='WARNING'):
                _, (watched, deadline) = await self.start()
            _equal(watched, set())
            if deadline is None:
                self.fail('No retry scheduled')
            _equal(await self.decision(), (set(), None))
            _equal(pack.call_count, 2)
            _equal(pack.call_args_list[0], pack.call_args_list[1])
            notify_train(self.root / 'evolis')
            await self.decision()
            _equal(pack.call_count, 2)
            # A promotion outside the watch set can still move develop.
            base.return_value = check.return_value = 'e' * 40
            notify_run_published(self.root, 'f' * 32, [{'task_name': 'land-promote', 'to': 'S'}])
            await self.decision()
            _equal(pack.call_count, 3)
            _equal(check.call_count, 3)
            _equal(self.fleet.read().revision, 2)
            _equal(self.index.current('develop'), None)

    async def test_pause_survives_restart_with_released_work_until_resume_wakes_worker(self):
        self.released_single()
        paused = self.fleet.set_pause(2, paused=True, reason='maintenance')
        with (
            patch.object(train_worker, 'live_train_base', return_value='d' * 40) as base,
            patch.object(train_worker, 'check_batch', return_value='d' * 40),
            patch.object(train_worker, 'pack_local') as pack,
        ):
            first, _ = await self.start()
            await self.stop(first)
            await self.start()
            notify_train(self.root / 'evolis')
            await self.decision()
            base.assert_not_called()
            pack.assert_not_called()
            _equal(self.fleet.read().state.pause_reason, 'maintenance')
            resumed = self.fleet.set_pause(paused.revision, paused=False)
            await self.decision()
            pack.assert_called_once()
            _equal(pack.call_args.args[2:], (resumed.revision, ('a' * 32,)))
            _equal(pack.call_args.kwargs['background'], True)

    async def test_bad_source_does_not_starve_peer_and_recovers_on_keyed_wake(self):
        bad, peer = 'a' * 32, 'b' * 32
        self.fleet.add(0, RunNode(bad, None))
        self.fleet.add(1, RunNode(peer, None))
        self.fleet.add(2, RunNode('child', _completed('c' * 32, '').car, after=(bad,), status='completed'))
        failures = [OSError('offline'), _completed(peer, ''), OSError('offline'), _completed(bad, '')]
        with patch.object(train_worker, 'register_source', side_effect=failures) as lookup:
            _, (watched, _) = await self.start()
            _equal(watched, {bad})
            # Pinning the peer committed a queue change during the first pass.
            _equal(await self.decision(), ({bad}, None))
            view = self.fleet.read()
            _equal(view.plan.ready, (peer,))
            _equal(view.plan.blocked['child'], (bad,))
            notify_run_published(self.root, bad)
            _equal(await self.decision(), (set(), None))
            await self.decision()
            _equal({bad, peer, 'child'}, set(self.fleet.read().plan.ready))
            _equal([call.args[-1] for call in lookup.call_args_list], [bad, peer, bad, bad])
