"""SQLite rollback, stale-owner rejection and contention for a confirmed isolation."""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from evolis.storage import train_dispatch
from evolis.storage.database import Database
from evolis.storage.train_queue import QueueChanged, QueueStorage

__all__: list[str] = []


class IsolationTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Database.for_profile(Path(tmp.name))
        self.storage = QueueStorage(self.db, 'develop')
        self.cars = [dict(source_run_id=k, fixed_tag='tag-' + k, head_sha=k * 40) for k in 'ab']
        common = dict(target='develop', pack_run_id='pack', operation_id='op', base_sha='f' * 40)
        self.selected = dict(common, revision=2, queue_revision=1, plan_id='plan', cars=self.cars)
        self.assembly = dict(common, status='assembled')
        self.receipt = dict(common, revision=2, queue_revision=1, suspect=self.cars[0], remaining_cars=self.cars[1:],
                            remaining_source_run_ids=['b'], attempt_status='superseded', next_route='native_single')
        self.key = 'train-disposition:pack'

    def prepare(self, *, parent=False):
        nodes: list[dict] = [dict(run_id=c['source_run_id'], status='completed', after=[],
                      car=dict(head=c['head_sha'], fixed_tag=c['fixed_tag'])) for c in self.cars]
        if parent:
            nodes[1]['after'].append('a')
        self.storage.write(0, json.dumps(dict(nodes=nodes, paused=False)), 'add')
        preview = dict(action='preview', operation_id=self.selected['operation_id'], status='succeeded',
                       resource_ref='plan', committed_revision=2)
        self.storage.publish(1, [], dict(run_id='train-operation:op', digest='test', actor='test',
                                         revision=0, receipt=preview))
        self.storage.claim_preview(self.selected)
        self.storage.checkpoint(self.selected, self.assembly)
        self.before = self.storage.snapshot()

    def apply(self):
        self.storage.isolate(self.selected, self.assembly, self.receipt, Mock())

    def unchanged(self):
        if self.storage.snapshot() != self.before or self.storage.read(identity=self.key) is not None:
            self.fail('Partial isolation survived')

    def test_audit_failure_rolls_back_queue_and_attempt(self):
        self.prepare()
        with patch.object(train_dispatch, 'append_audit', side_effect=OSError('audit unavailable')):
            try:
                self.apply()
            except OSError:
                pass
            else:
                self.fail('Ignored audit failure')
        self.unchanged()
        self.apply()
        recovered = QueueStorage(self.db, 'develop').read(identity=self.key)
        if not isinstance(recovered, dict) or recovered['receipt'] != self.receipt:
            self.fail('Missing durable receipt')

    def reject(self):
        try:
            self.apply()
        except QueueChanged:
            self.unchanged()
            return
        self.fail('Accepted changed ownership')

    def test_dependency_cannot_be_severed(self):
        self.prepare(parent=True)
        self.reject()

    def test_checkpoint_tail_pins_and_revision_fences(self):
        self.prepare()
        for target, key, value in [(self.assembly, 'status', 'changed'), (self.selected, 'tail', {'pack_id': 'front'}),
                                   (self.receipt, 'suspect', {'source_run_id': 'foreign'}),
                                   (self.receipt, 'remaining_cars', []),
                                   (self.receipt, 'remaining_source_run_ids', [])]:
            with patch.dict(target, {key: value}):
                self.reject()
        self.storage.write(1, self.before['queue'][1], 'edit')
        self.before = self.storage.snapshot()
        self.reject()

    def test_concurrent_calls_have_one_commit_and_one_audit(self):
        self.prepare()
        with ThreadPoolExecutor(max_workers=2) as pool:
            calls = [pool.submit(self.apply) for _ in range(2)]
        outcomes = [c.exception() for c in calls]
        if outcomes.count(None) != 1 or sum(isinstance(e, QueueChanged) for e in outcomes) != 1:
            self.fail(outcomes)
        with self.db.connect() as conn:
            rows = conn.execute('SELECT details_json FROM audit_events WHERE event_type = ?',
                                ('merge_train.attempt_superseded',)).fetchall()
        if [json.loads(row[0]) for row in rows] != [self.receipt]:
            self.fail('Missing or duplicate audit')
        view = self.storage.snapshot()
        expected = json.loads(self.before['queue'][1])
        expected['nodes'][0]['status'] = 'ejected'
        if json.loads(view['queue'][1]) != expected or view['revision'] != self.before['revision'] + 1:
            self.fail('Unrelated queue changes')
