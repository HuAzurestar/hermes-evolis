"""Tail preparation must leave the head and daemon responsive."""

import asyncio
from concurrent.futures import Future
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from evolis.storage.database import Database
from evolis.storage.train_dispatch import DispatchIndex
from evolis.storage.train_queue import QueueStorage
from evolis.surfaces.daemon import train_worker
from evolis.workflows.merge_train.fleet import Fleet
from evolis.workflows.merge_train.planning import Car
from evolis.workflows.merge_train.queue import RunNode


class TrainWorkerTest(IsolatedAsyncioTestCase):
    def test_moved_target_rebuilds_locally_without_replacing_live_reservation(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            db = Database.for_profile(root)
            fleet = Fleet(QueueStorage(db, 'develop'))
            index = DispatchIndex(db)
            car = Car('release-20261209000000-abc', 'a' * 40, fixed_tag='0.3.32.20261209000000.abc')
            fleet.add(0, RunNode('first', car, status='completed'))
            pack_id = 'c' * 32
            index.record_pack(pack_id, {'pack_id': pack_id, 'target': 'develop', 'queue_revision': 1,
                                        'base_sha': 'b' * 40, 'sources': [{'run_id': 'first'}]})
            pack = index.pack(pack_id)
            assert pack is not None
            original = index.dispatch('develop', 1, pack)
            with patch.object(train_worker, 'live_train_base', side_effect=['b' * 40, 'd' * 40, 'd' * 40]):
                assert train_worker._job(root, fleet, fleet.read()) == ((), '')
                assert train_worker._job(root, fleet, fleet.read()) == (('first',), 'd' * 40)
                assert index.current('develop') == original
                index.release_unbound('develop', pack_id, 1)
                assert train_worker._job(root, fleet, fleet.read()) == (('first',), 'd' * 40)
                assert index.current('develop') is None

    def test_refresh_pins_completed_parent_before_admitting_child(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            fleet = Fleet(QueueStorage(Database.for_profile(root), 'develop'))
            fleet.add(0, RunNode('parent', None))
            car = Car('release-20261209000000-abc', 'a' * 40, fixed_tag='0.3.32.20261209000000.abc')
            fleet.add(1, RunNode('child', car, after=('parent',), status='completed'))
            assert fleet.read().plan.blocked['child'] == ('parent',)
            parent = Car('release-20261209000001-abc', 'b' * 40, fixed_tag='0.3.32.20261209000001.abc')
            with patch.object(train_worker, 'register_source', return_value=RunNode('parent', parent, status='completed')):
                snapshot = train_worker._refresh(root, fleet)
            assert snapshot.plan.ready == ('parent', 'child')
            assert snapshot.state.nodes[0].pinned_car() == parent

    async def test_rebuilds_one_released_single_without_starting_tail(self):
        started = Future()
        release = Event()
        finished = Event()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            fleet = Fleet(QueueStorage(Database.for_profile(root), 'develop'))
            for index in range(3):
                stamp = f'2026120900000{index}-abc'
                car = Car('release-' + stamp, str(index + 1) * 40, fixed_tag='0.3.32.' + stamp.replace('-', '.'))
                fleet.add(index, RunNode(str(index), car, status='completed', no_pack=index == 0))

            index_store = DispatchIndex(fleet.storage.database)
            pack_id = 'd' * 32
            index_store.record_pack(pack_id, {'target': 'develop', 'queue_revision': 3, 'pack_id': pack_id,
                                              'base_sha': 'a' * 40, 'sources': [{'run_id': '0'}]})
            manifest = index_store.pack(pack_id)
            assert manifest is not None
            index_store.dispatch('develop', 3, manifest)
            index_store.release_unbound('develop', pack_id, 3)

            def pack(_root, _fleet, revision, batch, *, background):
                started.set_result((revision, batch, background))
                try:
                    release.wait(3)
                finally:
                    finished.set()

            with (patch.object(train_worker, 'live_train_base', return_value='f' * 40),
                  patch.object(train_worker, 'check_batch', return_value='f' * 40) as checked,
                  patch.object(train_worker, 'pack_local', side_effect=pack) as run):
                worker = asyncio.create_task(train_worker.prepack_loop(root))
                try:
                    observed = await asyncio.wait_for(asyncio.wrap_future(started), 3)
                    assert observed == (4, ('0',), True)
                    view = await asyncio.wait_for(asyncio.to_thread(fleet.read), 2)
                    assert view.plan.batches[0] == ('0',) and view.revision == 4
                    assert not finished.is_set()
                    checked.assert_called_once()
                    self.assertSequenceEqual(tuple(n.run_id for n in checked.call_args.args[1]), ('0',))
                    run.assert_called_once()
                finally:
                    worker.cancel()
                    release.set()
                    await asyncio.to_thread(finished.wait, 3)
                    await asyncio.gather(worker, return_exceptions=True)
