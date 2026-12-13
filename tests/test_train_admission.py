"""A verified tail receipt is independent of the promotion slot."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from evolis.storage.database import Database
from evolis.storage.train_dispatch import DispatchIndex
from evolis.storage.train_queue import QueueChanged, QueueStorage
from evolis.workflows.merge_train.fleet import Fleet
from evolis.workflows.merge_train.planning import Car
from evolis.workflows.merge_train.queue import RunNode

__all__: list[str] = []


def car(n):
    suffix = f'20261209000000-{n:03x}'
    return Car('release-' + suffix, f'{n:040x}', fixed_tag='0.3.31.' + suffix.replace('-', '.'))


class AdmissionTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Database.for_profile(Path(tmp.name))
        self.fleet = Fleet(QueueStorage(self.db, 'develop'))
        self.index = DispatchIndex(self.db)
        self.ids = [c * 32 for c in 'abcd']
        for i, key in enumerate(self.ids):
            self.fleet.add(i, RunNode(key, car(i + 1), status='pending' if i == 3 else 'completed',
                                      priority=10 if i == 3 else 0, no_pack=i == 0))
        self.pack = 'e' * 32
        self.index.record_pack(self.pack, {'pack_id': self.pack, 'version': '0.3.32', 'target': 'develop',
                                           'queue_revision': 4, 'sources': [{'run_id': self.ids[0]}]})
        saved = self.index.pack(self.pack)
        assert saved is not None
        self.reserved = self.index.dispatch('develop', 4, saved)

    def test_fourth_can_complete_without_moving_owner_or_reordering_approved_head(self):
        owner = self.index.bind('develop', self.pack, 'f' * 32)
        tail = self.ids[-1]
        self.fleet.complete(4, tail)
        reopened = Fleet(QueueStorage(self.db, 'develop'))
        self.assertEqual(self.index.current('develop'), owner)
        self.assertEqual(reopened.read().plan.ready, tuple(self.ids[:3]))
        self.assertEqual(reopened.read().deferred, (tail,))
        reopened.complete(4, tail, car=car(4))
        with self.assertRaises((ValueError, QueueChanged)):
            reopened.complete(4, tail, car=replace(car(4), head='b' * 40))
        reopened.finish_dispatch(owner, {'status': 'passed', 'fixed_tag': '0.3.32'})
        self.assertEqual(reopened.read().plan.ready, (tail, *self.ids[1:3]))
        self.assertEqual(reopened.read().deferred, ())
        old = self.index.pack(self.pack)
        assert old is not None
        with self.assertRaises(QueueChanged):
            self.index.dispatch('develop', 5, old)
        self.assertEqual(reopened.complete(4, tail, car=car(4)).revision, 5)
        with self.assertRaises(ValueError):
            reopened.add(5, RunNode('g' * 32, car(1), status='completed'))

    def test_concurrent_redelivery_and_rollback_on_stale_release(self):
        def callback(_):
            return Fleet(QueueStorage(self.db, 'develop')).complete(4, self.ids[-1], car=car(4)).deferred

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(callback, range(8))), [(self.ids[-1],)] * 8)
        with self.assertRaises(QueueChanged):
            self.index.release_unbound('develop', self.pack, 3)
        self.assertEqual(self.fleet.read().deferred, (self.ids[-1],))
        self.assertEqual(self.index.current('develop'), self.reserved)
        with self.db.connect() as conn:
            rows = conn.execute('SELECT details_json FROM audit_events').fetchall()
        self.assertEqual(sum('"source":' in row[0] for row in rows), 1)
        self.index.release_unbound('develop', self.pack, 4)
        self.assertEqual(self.fleet.read().plan.ready.count(self.ids[-1]), 1)

    def test_cancel_drains_once_and_never_reuses_head_approval(self):
        self.fleet.complete(4, self.ids[-1])
        self.index.release_unbound('develop', self.pack, 4)
        self.assertEqual(self.fleet.read().plan.ready, (self.ids[-1], *self.ids[:3]))
        self.assertEqual(self.fleet.read().deferred, ())
        with self.assertRaises(QueueChanged):
            self.index.release_unbound('develop', self.pack, 4)
