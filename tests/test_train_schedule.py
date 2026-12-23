"""Production wake path on a disposable Profile; never touches the operator queue."""

import asyncio
import os
import sys
import time
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

import test_run_store as fixture

from evolis.gateway.train_wake import listen_train, notify_train
from evolis.storage.database import Database
from evolis.storage.train_dispatch import DispatchIndex
from evolis.storage.train_queue import QueueStorage
from evolis.surfaces.daemon import train_schedule, train_worker
from evolis.workflows.merge_train.fleet import Fleet, QueueChanged
from evolis.workflows.merge_train.planning import Car
from evolis.workflows.merge_train.queue import RunNode, plan_queue

__all__: list[str] = []


class GraphTest(unittest.TestCase):
    def test_plans_and_failures(self):
        self.assertEqual(plan_queue([]).ready, ())
        nodes = tuple(RunNode(str(i), None, (str(i - 1),) if i else ()) for i in range(4096))
        self.assertEqual(plan_queue(nodes).blocked['4095'], ('4094',))
        parents = tuple(n.run_id for n in nodes)
        self.assertEqual(plan_queue((*nodes, RunNode('fan', None, parents))).blocked['fan'], parents)
        a = RunNode('a', Car('release-20261209000000-abc', 'a' * 40,
                             fixed_tag='0.3.66.20261209000000.abc'), status='completed', no_pack=True)
        b = RunNode('b', Car('release-20261209000001-abc', 'b' * 40,
                             fixed_tag='0.3.66.20261209000001.abc'), status='completed', after=('a',))
        self.assertEqual(plan_queue([b, a]).batches, (('a',), ('b',)))
        for graph, message in [([a, a], 'unique Run ID'), ([b], 'Invalid Run dependency'),
                               ([a, replace(b, after=('a', 'a'))], 'Invalid Run dependency'),
                               ([replace(a, after=('b',)), b], 'cycle'),
                               ([replace(a, status='landed'), replace(b, car=a.car)], 'already consumed')]:
            with self.subTest(error=message), self.assertRaisesRegex(ValueError, message):
                plan_queue(graph)


@unittest.skipUnless(os.name == 'posix', 'Unix daemon')
class WakeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.directory = self.root / 'evolis'
        self.db = Database.for_profile(self.root)
        self.fleet = Fleet(QueueStorage(self.db, 'develop'))
        self.observed = asyncio.Queue()

    async def next_decision(self):
        return await asyncio.wait_for(self.observed.get(), 3)

    async def start(self, *, hold=None):
        loop = asyncio.get_running_loop()
        decide = train_worker._decide

        def observed(*args):
            result = decide(*args)
            loop.call_soon_threadsafe(self.observed.put_nowait, result)
            if hold is not None:
                hold.wait(3)
            return result

        marker = patch.object(train_worker, '_decide', observed)
        marker.start()
        self.addCleanup(marker.stop)
        task = asyncio.create_task(train_worker.prepack_loop(self.root))
        self.addAsyncCleanup(self.stop, task)
        await self.next_decision()
        return task

    async def stop(self, task):
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_idle_no_read_git_or_business_write_and_cross_process_burst(self):
        await self.start()
        with patch.object(train_worker, '_refresh', wraps=train_worker._refresh) as refresh, \
                patch.object(train_worker, 'live_train_base') as git:
            notify_train(self.directory, 'b' * 32)
            await asyncio.sleep(.06)
            refresh.assert_not_called()
            git.assert_not_called()
            self.assertFalse(self.db.path.exists())
            child = await asyncio.create_subprocess_exec(
                sys.executable, '-B', '-c',
                'from evolis.gateway.train_wake import notify_train; from pathlib import Path; import sys; '
                'p=Path(sys.argv[1]); [notify_train(p) for _ in range(30)]', str(self.directory),
            )
            self.assertEqual(await child.wait(), 0)
            await self.next_decision()
            await asyncio.sleep(.05)
            refresh.assert_called_once()

    async def test_during_decision_and_restart(self):
        hold = Event()
        first = await self.start(hold=hold)
        try:
            self.fleet.add(0, RunNode('a' * 32, None))
            self.fleet.configure(1, 2)
        finally:
            hold.set()
        self.assertEqual((await self.next_decision())[1], {'a' * 32})
        await self.stop(first)
        self.assertFalse((self.directory / 'train-develop.fifo').exists())
        self.fleet.remove(2, 'a' * 32)
        with patch.object(train_worker, '_refresh', wraps=train_worker._refresh) as refresh:
            await self.start()
            refresh.assert_called_once()

    async def test_committed_run_pack_target_and_rollback(self):
        case = fixture.RunStoreTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        key = case.create()
        queue = Fleet(QueueStorage(Database.for_profile(case.profile), 'develop'))
        queue.add(0, RunNode(key, None))
        self.root = case.profile
        await self.start()
        case.claim(key)
        self.assertIn(key, (await self.next_decision())[1])
        with self.assertRaises(QueueChanged):
            queue.remove(0, key)
        Fleet(QueueStorage(queue.storage.database, 'main')).configure(0, 2)
        await asyncio.sleep(.05)
        self.assertTrue(self.observed.empty())
        pack_id = 'c' * 32
        DispatchIndex(queue.storage.database).record_pack(pack_id, {'target': 'develop', 'pack_id': pack_id})
        await self.next_decision()
        self.assertEqual(queue.read().revision, 1)

    async def test_missing_event_and_expiry(self):
        with patch.object(train_schedule, 'RECONCILE_SECONDS', .2):
            await self.start()
            with patch('evolis.storage.train_events.notify_train'):
                self.fleet.add(0, RunNode('d' * 32, None))
            self.assertIn('d' * 32, (await self.next_decision())[1])
        now = time.time()
        with patch.object(train_schedule.RunStore, 'read', return_value={}), \
                patch.object(train_schedule, 'pending_clarify', side_effect=[
                    ({}, {'authorization': {'expires': when}}) for when in (now + 20, now - 1, now + .08)
                ]):
            schedule = train_schedule.Schedule()
            schedule.deadline = train_schedule.approval_deadline(self.root, {'a', 'b', 'c'})
            self.assertEqual(schedule.deadline, now + .08)
            await asyncio.wait_for(schedule.wait(), 1)
            self.assertGreaterEqual(time.time(), now + .07)

    async def test_never_write_or_remove_foreign_file(self):
        self.directory.mkdir()
        path = self.directory / 'train-develop.fifo'
        path.write_bytes(b'foreign')
        with self.assertLogs('evolis.gateway.train_wake', level='WARNING'), listen_train(self.directory, self.fail):
            notify_train(self.directory)
        self.assertEqual(path.read_bytes(), b'foreign')
