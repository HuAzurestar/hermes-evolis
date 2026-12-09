"""Tail preparation must leave the head and daemon responsive."""

import asyncio
from concurrent.futures import Future
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from evolis.storage.database import Database
from evolis.storage.train_queue import QueueStorage
from evolis.surfaces.daemon import train_worker
from evolis.workflows.merge_train.fleet import Fleet
from evolis.workflows.merge_train.planning import Car
from evolis.workflows.merge_train.queue import RunNode


class TrainWorkerTest(IsolatedAsyncioTestCase):
    async def test_prepares_tail_once_without_reserving_head(self):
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

            def pack(_root, _fleet, revision, batch, *, background):
                started.set_result((revision, batch, background))
                try:
                    release.wait(3)
                finally:
                    finished.set()

            with patch.object(train_worker, 'pack_local', side_effect=pack) as run:
                worker = asyncio.create_task(train_worker.prepack_loop(root))
                try:
                    observed = await asyncio.wait_for(asyncio.wrap_future(started), 3)
                    assert observed == (3, ('1', '2'), True)
                    view = await asyncio.wait_for(asyncio.to_thread(fleet.read), 2)
                    assert view.plan.batches[0] == ('0',) and view.revision == 3
                    assert not finished.is_set()
                    run.assert_called_once()
                finally:
                    worker.cancel()
                    release.set()
                    await asyncio.to_thread(finished.wait, 3)
                    await asyncio.gather(worker, return_exceptions=True)
