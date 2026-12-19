"""Start at the isolation storage boundary, not another Actions/triage run."""

from unittest.mock import Mock, patch
from uuid import uuid4

import test_train_actions_plan as fixture

from evolis.connectors.git.workspace import WorkspaceError
from evolis.core.session_binding import Caller
from evolis.storage.train_dispatch import DispatchIndex, QueueChanged
from evolis.train.graph import digest
from evolis.workflows.merge_train.dispatch import LandingBlocked, requires_native_pack, reserve_dispatch
from evolis.workflows.merge_train.pack_service import LocalPackGate, pack_local
from evolis.workflows.release_promote.train_binding import prepare_selected

__all__: list[str] = []


class AfterIsolation(fixture.PlanFixture):
    with_triage = True

    def supersede(self):
        self.configure()
        self.prepare(conflict=False)
        previous = self.plan()['plan']
        storage = self.fleet.storage
        saved = storage.read(identity='train-selection:' + self.request['operation_id'])
        if not isinstance(saved, dict):
            self.fail('Missing selection')
        selected = saved['selection']
        cars = selected['cars']
        rest = cars[:1] + cars[2:]
        # Fixture decision only. The integration under test starts at committed supersession.
        record = {k: selected[k] for k in ('pack_run_id', 'operation_id', 'revision', 'queue_revision',
                                           'target', 'base_sha')}
        record.update(suspect=cars[1], remaining_cars=rest, remaining_source_run_ids=[c['source_run_id'] for c in rest],
                      attempt_status='superseded', decision='isolate', selection_digest=digest(selected),
                      assembly_digest=digest(self.assembly['assembly']), applied=True)
        storage.isolate(selected, self.assembly['assembly'], record, Mock())
        if 'error' not in self.plan():
            self.fail('Old gate still accepts a superseded assembly')
        history = self.fetch('assembly/' + selected['operation_id'])
        if not history['stale'] or history['cars'] != cars or history['dispatch_receipt'] is not None:
            self.fail('Old selection lost its pins or acquired a dispatch')
        display = self.fetch('assembly')
        if (display != self.cli('assembly', 'show') or display['dispatch_slot'] is not None
                or [b['cars'] for b in display['batches']] != [rest]
                or display['batches'][0]['plan_id'] == selected['plan_id']
                or display['queue_revision'] != selected['queue_revision'] + 1):
            self.fail('Fresh preview did not preserve exactly the ordered surviving pins')
        return previous, record

    def check_history(self, record):
        storage = self.fleet.storage
        row = storage.read(identity='train-disposition:' + record['pack_run_id'])
        if not isinstance(row, dict) or row['receipt'] != record or storage.snapshot()['dispatch']:
            self.fail('Readmission overwrote the old decision or dispatched a promotion')


class PairTests(AfterIsolation):
    source_numbers = (1, 2, 3)

    def test_new_preview_run_assembly_and_gate_for_ordered_pair(self):
        previous, record = self.supersede()
        fresh = self.preview()
        members = record['remaining_source_run_ids']
        if fresh['ordered_source_run_ids'] != members or fresh['operation_id'] == previous['operation_id']:
            self.fail('Reused stale preview')
        try:
            pack_local(self.root, self.fleet, fresh['queue_revision'], tuple(members))
        except LandingBlocked as exc:
            if str(exc) != 'native_pack_required':
                self.fail(str(exc))
        else:
            self.fail('Local preparation bypassed the native workflow')
        # Explicit new caller, as at the manual Pack entry; do not reuse the old session.
        self.request = fresh
        self.caller = Caller(uuid4().hex, uuid4().hex)
        self.prepare(conflict=False)
        if 'error' not in self.plan(assembly_call_id=previous['assembly_call_id']):
            self.fail('Accepted the prior Run assembly receipt')
        current = self.plan()
        plan = current['plan']
        keys = ('pack_run_id', 'operation_id', 'selection_digest', 'assembly_digest', 'claim_id', 'trigger_id')
        if (any(plan[k] == previous[k] for k in keys) or plan['pack_run_id'] != self.key
                or [m['source_run_id'] for m in self.assembly['assembly']['merges']] != members
                or plan['operation_id'] != fresh['operation_id'] or current['triggered'] or current['ready']
                or self.finish(current) or 'error' not in self.gate()):
            self.fail('Replacement must reach its own untriggered and locked gate')
        self.check_history(record)


class SingleTests(AfterIsolation):
    def test_single_uses_new_revision_and_own_gate(self):
        previous, record = self.supersede()
        ids = tuple(record['remaining_source_run_ids'])
        revision = self.fleet.read().revision
        try:
            pack_local(self.root, self.fleet, record['queue_revision'], ids)
        except QueueChanged:
            pass
        else:
            self.fail('Old queue revision accepted')

        with patch.object(LocalPackGate, 'execute', side_effect=AssertionError('unexpected installation')) as run:
            result = pack_local(self.root, self.fleet, revision, ids)
            run.assert_not_called()
        manifest = DispatchIndex(self.fleet.storage.database).pack(result.pack_id)
        if (not manifest or requires_native_pack(manifest) or result.pack_id == previous['pack_run_id']
                or manifest['queue_revision'] != revision or [m['run_id'] for m in manifest['sources']] != list(ids)
                or manifest['single']['stage'] != 'assembled_pending_verification'
                or not result.preparation.result.candidate
                or manifest['head_sha'] != result.preparation.result.candidate.head
                or manifest['head_sha'] == previous['head_sha'] or result.preparation.accepted != ids):
            self.fail('Single source did not obtain an independent gate and manifest')
        self.check_history(record)
        self.check_binding(manifest, record)

    def check_binding(self, manifest, record):
        index = DispatchIndex(self.fleet.storage.database)
        pack = manifest['pack_id']
        revision = manifest['queue_revision']
        slot = reserve_dispatch(self.root, self.fleet, revision, pack)
        if slot != index.current('develop') or slot.get('promotion_run_id') or 'pack_checkout' in slot:
            self.fail('Single preparation inherited an owner or Pack Checkout')
        authorize = Mock()
        legacy = Mock(side_effect=AssertionError('Unexpected fallback'))
        owner = uuid4().hex
        args = dict(target='develop', train_pack_id=pack)

        def bind(key, anchor):
            return prepare_selected(self.repo, args, (self.root, key, anchor, authorize), legacy)

        bad = record['suspect']['source_run_id']
        source = record['remaining_source_run_ids'][0]
        try:
            bind(owner, bad)
        except WorkspaceError as exc:
            if 'not in this dispatched train' not in str(exc) or index.current('develop') != slot:
                self.fail('Bad anchor changed the dispatch')
        else:
            self.fail('Ejected source bound the replacement')
        authorize.assert_not_called()
        with patch('evolis.train.promotion._anchor', return_value='fixture-issue'):
            plan = bind(owner, source)
        current = index.current('develop')
        if (not current or current['promotion_run_id'] != owner or plan['train']['pack_id'] != pack
                or plan['train']['head_sha'] != manifest['head_sha']
                or plan['source_sha'] != manifest['sources'][0]['head_sha']):
            self.fail('Wrong owner or source pin')
        try:
            bind(uuid4().hex, source)
        except WorkspaceError as exc:
            if 'already belongs' not in str(exc) or current != index.current('develop'):
                self.fail('Unexpected replacement of first owner')
        else:
            self.fail('Second owner accepted')
        if list(authorize.call_args_list) != [((), {}), ((), {})]:
            self.fail('Expected authorization before binding and inside its transaction')
        legacy.assert_not_called()
