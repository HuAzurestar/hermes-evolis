"""Manual choice after front retirement. Only local Git, temporary SQLite and operator HTTP."""

import json
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import test_train_pack_assembly as fixture
from train_single_fixture import prepared

from evolis.contracts.train_board import SelectFirst
from evolis.storage.train_queue import QueueChanged
from evolis.surfaces.train_board import TrainBoard
from evolis.train.graph import PROMOTE
from evolis.workflows.merge_train import dispatch

__all__: list[str] = []


class OvertakeTests(fixture.base.PackFixture):
    key: str
    path: Path
    call: str
    seed = fixture.AssemblyTests.seed
    begin_pack = fixture.AssemblyTests.begin_pack
    invoke = fixture.AssemblyTests.invoke
    accept = fixture.AssemblyTests.accept
    dependent = False

    def fixture(self, issue, number, *, pending=False):
        key = super().fixture(issue, number, pending=pending)
        if self.dependent and pending:
            rows = self.fetch('dag')['nodes']
            parent = next(n for n in rows if n['workflow_id'] == PROMOTE and n['source_run_id'] == self.ids[1])
            row = rows[-1]
            self.post(self.change('set_deps', node_id=row['node_id'], generation=row['generation'],
                                  after=[*row['after'], parent['node_id']]))
        return key

    def freeze(self):
        self.index, self.front, self.request = self.behind()
        tags = patch('evolis.connectors.github.merge_train.GitHubTrainVcs.fixed_tags', return_value=frozenset())
        tags.start()
        self.addCleanup(tags.stop)
        self.caller = fixture.Caller(uuid4().hex, uuid4().hex)
        self.service = fixture.SessionBinding(self.root)
        self.checkout = fixture.Checkout(self.service, fixture.BUILTIN_ACCEPTANCE)
        self.begin_pack()
        self.op = self.request['operation_id']
        self.history = self.fetch('assembly/' + self.op)
        self.last = self.ids[-1]

    def land(self, *, ready=True):
        if ready:
            self.fleet.complete(self.front['queue_revision'], self.last)
        head = fixture.base.flow.TrainScenario.commit_file(self.repo, 'landed-first', 'first')
        self.fleet.finish_dispatch(self.front, dict(status='passed', fixed_tag='0.3.32', merge_sha=head))
        return head

    def choice(self):
        view = self.fetch('dag')
        row = next(n for n in view['nodes'] if n['source_run_id'] == self.last and n['workflow_id'] == PROMOTE)
        return self.change('select_first', node_id=row['node_id'], generation=row['generation'],
                           expected_queue_revision=view['queue_revision'], expected_target_epoch=view['target_epoch'],
                           source_run_id=self.last, previous_tail_operation_id=self.op,
                           confirm='select-single-before-tail')

    @contextmanager
    def rejected(self, error=QueueChanged):
        try:
            yield
        except error:
            return
        self.fail('Expected admission to fail closed')

    def manifest(self, base):
        pack = uuid4().hex
        queue = self.fleet.read()
        pin = next(n for n in queue.state.nodes if n.run_id == self.last).pinned_car()
        source = dict(run_id=self.last, branch=pin.branch, head_sha=pin.head, tag=pin.fixed_tag)
        row = dict(pack_id=pack, version='0.3.33', target='develop', queue_revision=queue.revision,
                   base_sha=base, head_sha='b' * 40, tree_sha='c' * 40, sources=[source], ejected=[])
        self.index.record_pack(pack, prepared(self.root, row))
        return queue.revision, pack

    def test_explicit_choice_then_separate_reservation_and_fresh_assembly(self):
        self.freeze()
        old = self.invoke()
        if not old.get('ready'):
            self.fail(str(old))
        before = self.land()
        self.post(self.choice() | {'confirm': 'dispatch'}, expected=400)
        payload = self.choice()
        stale = self.manifest(before)
        with patch.object(dispatch, 'check_dispatch_live') as live, self.rejected():
            dispatch.reserve_dispatch(self.root, self.fleet, *stale)
        live.assert_not_called()
        if self.fetch('assembly')['previous_tail_operation_id'] != self.op:
            self.fail('Missing predecessor link')
        op = self.post(payload)
        if op != self.post(payload) or op != self.cli('operations', 'show', op['operation_id']):
            self.fail('Unstable operator receipt')
        view = self.cli('assembly', 'show')
        if (view != self.fetch('assembly') or view['revision'] != op['committed_revision']
                or view['queue_revision'] != stale[0] + 1 or view['dispatch_slot'] or view['previous_tail_operation_id']
                or view['first_batch_comparison']['status'] != 'aligned' or op['resource_ref'] != self.last
                or self.fleet.read().plan.batches != ((self.last,), tuple(self.ids[1:3]))):
            self.fail('Expected a paired plan change, not dispatch')
        with self.rejected():
            dispatch.reserve_dispatch(self.root, self.fleet, *stale)
        revision, pack = self.manifest(before)
        with patch.object(dispatch, 'check_dispatch_live') as live:
            dispatch.reserve_dispatch(self.root, self.fleet, revision, pack)
        live.assert_called_once()
        owner = self.index.bind('develop', pack, uuid4().hex)
        head = fixture.base.flow.TrainScenario.commit_file(self.repo, 'landed-last', 'last')
        self.fleet.finish_dispatch(owner, dict(status='passed', fixed_tag='0.3.33', merge_sha=head))
        saved = self.fetch('assembly/' + self.op)
        if not saved['stale'] or saved['cars'] != self.history['cars'] or self.accept(old['call_id']):
            self.fail('Old assembly must remain historical, never acceptable')
        prior = self.key
        self.caller = fixture.Caller(uuid4().hex, uuid4().hex)
        self.request = self.preview()
        self.begin_pack()
        result = self.invoke()
        fresh = result['assembly']
        if (self.key == prior or self.request['operation_id'] == self.op or fresh['base_sha'] != head
                or fresh['head_sha'] == old['assembly']['head_sha'] or fresh['dispatchable']
                or self.accept(old['call_id']) or not self.accept(result['call_id'])):
            self.fail('Only the new assembly on the new base may pass assembly checkout')

    def test_active_slot_then_not_ready(self):
        self.freeze()
        self.post(self.choice(), expected=409)
        self.land(ready=False)
        self.post(self.choice(), expected=409)

    def test_hard_promotion_dependency_cannot_be_skipped(self):
        self.dependent = True
        self.freeze()
        self.land()
        self.post(self.choice(), expected=409)

    def test_mismatched_pins_versions_and_idempotency(self):
        self.freeze()
        self.land()
        payload = self.choice()
        for field in ('expected_revision', 'expected_queue_revision', 'expected_target_epoch', 'generation'):
            self.post(payload | {field: payload[field] + 1}, expected=409)
        for field in ('source_run_id', 'node_id', 'previous_tail_operation_id'):
            self.post(payload | {field: uuid4().hex}, expected=409)
        self.post(payload)
        self.post(payload | {'source_run_id': self.ids[1]}, expected=409)
        self.post(payload | {'idempotency_key': str(uuid4())}, expected=409)

    def test_delivery_receipt_drift_does_not_advance(self):
        self.freeze()
        self.land()
        path = self.root / 'evolis' / 'runs' / self.last / 'run.json'
        source = json.loads(path.read_bytes())
        source['decisions'][-2]['result']['merge_sha'] = self.base
        path.write_text(json.dumps(source), encoding='utf-8')
        before = self.fleet.storage.snapshot()
        self.post(self.choice(), expected=409)
        if before != self.fleet.storage.snapshot():
            self.fail('Invalid delivery changed the queue')

    def test_new_current_selection_wins_without_moving_the_revision(self):
        self.freeze()
        self.land()
        self.request = self.preview()
        payload = self.choice()
        self.caller = fixture.Caller(uuid4().hex, uuid4().hex)
        self.begin_pack()
        self.post(payload, expected=409)
        if self.fetch('assembly/' + self.request['operation_id'])['stale']:
            self.fail('A fresh selection was invalidated')

    def test_failure_after_queue_update_rolls_back_both_plans_and_receipt(self):
        self.freeze()
        self.land()
        payload = self.choice()
        before = self.fleet.storage.snapshot()
        with patch('evolis.storage.train_queue.commit_board', side_effect=QueueChanged('fixture')):
            self.post(payload, expected=409)
        if before != self.fleet.storage.snapshot():
            self.fail('Partial queue commit')
        self.post(payload)

    def test_preview_race_loses_at_writer_lock(self):
        self.freeze()
        self.land()
        view = TrainBoard(self.root)
        payload = SelectFirst.model_validate(self.choice())
        self.preview()
        before = self.fleet.storage.snapshot()
        with self.rejected():
            view.apply(payload, actor='dashboard-operator')
        if before != self.fleet.storage.snapshot():
            self.fail('Stale writer changed the board')
