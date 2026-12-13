"""Train landing reconciliation against a real disposable Profile database."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from evolis.storage.database import Database
from evolis.storage.train_dispatch import DispatchIndex
from evolis.storage.train_queue import QueueChanged, QueueStorage
from evolis.workflows.merge_train.dispatch import release_cancelled, reserve_dispatch
from evolis.workflows.merge_train.fleet import Fleet
from evolis.workflows.merge_train.planning import Car
from evolis.workflows.merge_train.queue import RunNode
from evolis.workflows.release_promote.train_landing import complete_train_landing


class TrainLandingTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        database = Database.for_profile(self.root)
        self.fleet = Fleet(QueueStorage(database, 'develop'))
        self.index = DispatchIndex(database)
        self.owner = {'run_id': 'a' * 32}
        self.pack_id = 'b' * 32
        self.car_ids = ('c' * 32, 'd' * 32, 'e' * 32)
        sources = []
        for i, run_id in enumerate(self.car_ids):
            suffix = f'2026120900000{i}-abc'
            car = Car('release-' + suffix, str(i + 1) * 40, fixed_tag='0.3.31.' + suffix.replace('-', '.'))
            parents = self.car_ids[i - 1:i] if i else ()
            self.fleet.add(i, RunNode(run_id, car, after=parents, status='completed'))
            sources.append({'run_id': run_id, 'branch': car.branch, 'head_sha': car.head, 'tag': car.fixed_tag})
        manifest = {'pack_id': self.pack_id, 'target': 'develop', 'queue_revision': 3, 'version': '0.3.32',
                    'sources': sources[:2], 'base_sha': '1' * 40, 'head_sha': '2' * 40, 'tree_sha': '3' * 40}
        self.index.record_pack(self.pack_id, manifest)
        saved = self.index.pack(self.pack_id)
        assert saved is not None
        self.index.dispatch('develop', 3, saved)
        self.index.bind('develop', self.pack_id, self.owner['run_id'])
        self.facts = {'base_branch': 'develop', 'fixed_tag': manifest['version'], 'tree_sha': manifest['tree_sha'],
                      'merge_sha': '4' * 40, 'train': {'pack_id': self.pack_id}}

    def reconcile(self, status):
        receipt = {key: self.facts[key] for key in ('merge_sha', 'fixed_tag', 'tree_sha')}
        receipt.update(status=status, stats_ref='probe-fixture/report.json')
        module = 'evolis.workflows.release_promote.train_landing'
        with (patch(module + '._smoke', return_value=receipt) as probe,
              patch(module + '._recovery_offer', return_value={'state': 'local_revert_prepared'}) as recovery):
            result = complete_train_landing(self.root, self.owner, self.root, self.facts)
            assert complete_train_landing(self.root, self.owner, self.root, self.facts) == result
            probe.assert_called_once()
            assert recovery.call_count == (1 if status == 'failed' else 0)
        return result

    def test_success_marks_only_landed_cars_and_releases_slot(self):
        result = self.reconcile('passed')
        assert result['ready'] and result['train_queue_revision'] == 4
        view = self.fleet.read()
        assert tuple(node.status for node in view.state.nodes) == ('landed', 'landed', 'completed')
        assert view.plan.ready == self.car_ids[2:]
        assert self.index.current('develop') is None
        first = self.index.outcome(self.pack_id)
        assert first is not None
        next_id = 'f' * 32
        self.index.record_pack(next_id, {'pack_id': next_id, 'target': 'develop', 'queue_revision': 4,
                                         'sources': [{'run_id': self.car_ids[2]}]})
        next_pack = self.index.pack(next_id)
        assert next_pack is not None
        assert self.index.dispatch('develop', 4, next_pack)['pack_id'] == next_id
        assert self.index.outcome(self.pack_id) == first

    def test_unavailable_smoke_neither_clears_slot_nor_advances_queue(self):
        with patch('evolis.workflows.release_promote.train_landing._smoke', return_value=None):
            result = complete_train_landing(self.root, self.owner, self.root, self.facts)
        assert not result['ready'] and result['state'] == 'train_post_smoke_unavailable'
        assert self.fleet.read().revision == 3
        assert self.index.current('develop') is not None
        assert self.index.outcome(self.pack_id) is None

    def test_tail_ejection_does_not_invalidate_a_reserved_head(self):
        with self.assertRaisesRegex(QueueChanged, 'reserved dispatch takes precedence'):
            self.fleet.eject_batch(3, self.car_ids[2:], background=True)
        assert self.fleet.read().revision == 3
        self.reconcile('passed')
        assert self.fleet.eject_batch(4, self.car_ids[2:], background=True).plan.ready == ()

    def test_only_exact_unbound_reservation_can_be_released(self):
        with self.assertRaisesRegex(QueueChanged, 'unbound reservation'):
            self.index.release_unbound('develop', self.pack_id, 3)
        self.reconcile('passed')
        next_id = 'f' * 32
        self.index.record_pack(next_id, {'pack_id': next_id, 'target': 'develop', 'queue_revision': 4})
        next_pack = self.index.pack(next_id)
        assert next_pack is not None
        self.index.dispatch('develop', 4, next_pack)
        with self.assertRaisesRegex(QueueChanged, 'queue changed'):
            self.index.release_unbound('develop', next_id, 3)
        receipt = self.index.release_unbound('develop', next_id, 4)
        assert receipt['phase'] == 'released' and self.index.current('develop') is None
        assert self.fleet.read().revision == 5
        with self.assertRaisesRegex(QueueChanged, 'No current dispatch'):
            self.index.bind('develop', next_id, self.owner['run_id'])

    def test_smoke_failure_atomically_fuses_queue_without_marking_cars_landed(self):
        result = self.reconcile('failed')
        assert not result['ready'] and result['state'] == 'train_post_smoke_failed'
        assert result['train_smoke']['recovery']['state'] == 'local_revert_prepared'
        view = self.fleet.read()
        assert view.state.paused and view.plan.ready == self.car_ids
        current = self.index.current('develop')
        assert current and current['phase'] == 'post_smoke_failed'
        with self.assertRaises(QueueChanged):
            reserve_dispatch(self.root, self.fleet, view.revision, self.pack_id)
        assert self.index.current('develop') == current
        with self.assertRaisesRegex(QueueChanged, 'before resuming'):
            self.fleet.set_pause(4, paused=False)

    def test_cancelled_owner_can_release_after_ready_but_not_after_merge_intent(self):
        owner = {'definition': {'id': 'evolis-release-promote'}, 'task_states': {'land': 'B'},
                 'control': {}, 'decisions': []}
        with patch('evolis.workflows.merge_train.dispatch.RunStore.read', return_value=owner) as read:
            with self.assertRaisesRegex(QueueChanged, 'Cancel the owning promotion'):
                release_cancelled(self.root, self.fleet, 3, self.pack_id)
            owner['control'] = {'cancelled': True}
            intent = {'kind': 'delivery_write_intent', 'tool_name': 'evolis_land_promote'}
            head = '2' * 40
            ready = {**intent, 'write_key': 'ready:' + head}
            for blocked in (intent, {**intent, 'write_key': 'merge:' + head},
                            {**intent, 'write_key': 'merge-retry:' + head}):
                owner['decisions'] = [ready, blocked]
                with self.assertRaisesRegex(QueueChanged, 'Landing may have started'):
                    release_cancelled(self.root, self.fleet, 3, self.pack_id)
            owner['decisions'] = [ready]
            with self.assertRaisesRegex(QueueChanged, 'queue changed'):
                release_cancelled(self.root, self.fleet, 2, self.pack_id)
            receipt = release_cancelled(self.root, self.fleet, 3, self.pack_id)
        read.assert_called_with(self.owner['run_id'])
        assert receipt['phase'] == 'released' and self.index.current('develop') is None
        assert self.fleet.read().revision == 4

    def test_verified_rollback_ejects_failed_cars_and_requires_explicit_resume(self):
        self.reconcile('failed')
        active = self.index.current('develop')
        assert active is not None
        failed = self.index.outcome(self.pack_id)
        rollback = {'pull_request': '42', 'merge_sha': '5' * 40}
        with self.assertRaises(QueueChanged):
            self.fleet.recover_dispatch(active, 3, rollback)
        recovered = self.fleet.recover_dispatch(active, 4, rollback)
        assert recovered['queue_revision'] == 5 and recovered['rollback'] == rollback
        assert self.index.current('develop') is None and self.index.outcome(self.pack_id) == failed
        view = self.fleet.read()
        assert view.state.paused and view.plan.ready == ()
        assert tuple(node.status for node in view.state.nodes) == ('ejected', 'ejected', 'completed')
        assert not self.fleet.set_pause(5, paused=False).state.paused
