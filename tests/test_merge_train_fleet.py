"""Train graph transactions against real disposable Profile databases."""

import shutil
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from evolis.storage.database import MIGRATIONS, Database
from evolis.storage.train_queue import QueueStorage
from evolis.workflows.merge_train.fleet import Fleet, QueueChanged
from evolis.workflows.merge_train.planning import Car
from evolis.workflows.merge_train.queue import RunNode, Status

__all__: list[str] = []


def _car(number: int, status: Status = 'completed') -> RunNode:
    tail = f'20261209000000-{number:03x}'
    tag = '0.3.29.' + tail.replace('-', '.')
    return RunNode(f'run-{number}', Car(f'release-{tail}', f'{number:040x}', fixed_tag=tag), status=status)


class FleetTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.database = Database.for_profile(self.root)
        self.fleet = Fleet(QueueStorage(self.database, 'develop'))

    def test_reads_do_not_create_or_migrate(self):
        assert self.fleet.read().revision == 0
        assert not self.database.path.exists()
        migrations = self.root / 'previous-migrations'
        migrations.mkdir()
        for name in ('0001_foundation.sql', '0002_trajectory_v1.sql'):
            shutil.copyfile(MIGRATIONS / name, migrations / name)
        previous = Database(self.database.path, migrations=migrations)
        with previous.connect():
            pass
        assert self.fleet.read().revision == 0
        with previous.connect() as conn:
            assert conn.execute('PRAGMA user_version').fetchone() == (2,)
        assert self.fleet.add(0, _car(1)).revision == 1
        with self.database.connect() as conn:
            assert conn.execute('PRAGMA user_version').fetchone() == (3,)

    def test_reopens_graph_and_replacement_keeps_dependents_blocked_until_completion(self):
        self.fleet.add(0, _car(1))
        self.fleet.add(1, _car(2))
        self.fleet.add_dependency(2, 'run-2', 'run-1')
        self.fleet.eject(3, 'run-1')
        self.fleet.replace_ejected(4, 'run-1', _car(3, 'pending'))
        reopened = Fleet(QueueStorage(Database.for_profile(self.root), 'develop'))
        snapshot = reopened.read()
        assert snapshot.revision == 5
        assert snapshot.plan.blocked['run-2'] == ('run-3',)
        assert reopened.complete(5, 'run-3').plan.ready == ('run-3', 'run-2')
        assert reopened.configure(6, 1).plan.batches == (('run-3',), ('run-2',))
        assert reopened.set_pause(7, paused=True, reason='operator review').state.paused
        assert self.fleet.read().state.pause_reason == 'operator review'
        assert not self.fleet.set_pause(8, paused=False).state.paused

    def test_racing_writes_commit_one_revision_and_one_audit_event(self):
        barrier = Barrier(2)

        def client(number):
            fleet = Fleet(QueueStorage(Database.for_profile(self.root), 'develop'))
            barrier.wait(timeout=10)
            try:
                return fleet.add(0, _car(number)).revision
            except QueueChanged:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            revisions = list(pool.map(client, (1, 2)))
        assert revisions.count(1) == 1
        assert revisions.count(None) == 1
        with self.database.connect() as conn:
            assert conn.execute('SELECT count(*) FROM audit_events').fetchone() == (1,)
        assert Fleet(QueueStorage(self.database, 'main')).read().revision == 0
