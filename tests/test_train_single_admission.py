"""Single-car policy must survive the gap between a live probe and the slot transaction."""

import json
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import test_train_board as board
from test_train_admission import car
from train_single_fixture import prepared

from evolis.contracts.train_board import AssemblyPreview, BindDelivery, DeclareWorkflow, SetDependencies, SetPolicy
from evolis.storage.train_dispatch import DispatchIndex, QueueChanged
from evolis.surfaces.train_board import TrainBoard
from evolis.train.graph import HEAT, PROMOTE
from evolis.workflows.merge_train import dispatch, pack_service

__all__: list[str] = []

_TARGET = 'develop'
_PACK = 'e' * 32


class SingleAdmissionTests(TestCase):
    fixture = board.BoardTest.fixture

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = str(uuid4())
        for flow in (HEAT, PROMOTE):
            board.AssetManager(self.root).mutate('install', flow)
        self.fleet = board.Fleet(board.QueueStorage(board.Database.for_profile(self.root), _TARGET))
        self.index = DispatchIndex(self.fleet.storage.database)
        self.issue = str(uuid4())
        self.key = self.fixture(self.issue, 1)
        self.path = self.root / 'evolis' / 'runs' / self.key / 'run.json'

    def change(self, model, **fields):
        view = TrainBoard(self.root)
        edit = model(expected_revision=view.view['revision'], idempotency_key=str(uuid4()), **fields)
        return view.apply(edit, actor='operator')['resource_ref']

    def declare(self, issue, workflow=HEAT, after=()):
        return self.change(DeclareWorkflow, action='declare', project_id=self.project, issue_id=issue,
                           workflow_id=workflow, after=list(after))

    def pair(self, issue, key):
        heat = self.declare(issue)
        promo = self.declare(issue, PROMOTE, [heat])
        self.change(BindDelivery, action='bind', node_id=heat, generation=1, run_id=key)
        return heat, promo

    def block(self, heat, promo):
        parent = self.declare(str(uuid4()))
        self.change(SetDependencies, action='set_deps', node_id=promo, generation=1, after=[heat, parent])

    def prepare(self):
        rev = self.fleet.read().revision
        pin = car(1)
        source = dict(run_id=self.key, branch=pin.branch, head_sha=pin.head, tag=pin.fixed_tag)
        row = dict(pack_id=_PACK, target=_TARGET, queue_revision=rev, sources=[source],
                   base_sha='b' * 40, head_sha='c' * 40, tree_sha='d' * 40, version='0.3.33', ejected=[])
        self.index.record_pack(_PACK, prepared(self.root, row))
        return rev

    def reserve(self, revision):
        return dispatch.reserve_dispatch(self.root, self.fleet, revision, _PACK)

    @contextmanager
    def denied(self):
        try:
            yield
        except QueueChanged:
            return
        self.fail('Expected admission denial')

    def empty_slot(self):
        if self.index.last_dispatch(_TARGET) is not None:
            self.fail('Rejected attempt wrote the dispatch slot')

    def rejected(self):
        rev = self.prepare()
        with patch.object(dispatch, 'check_dispatch_live') as live, self.denied():
            self.reserve(rev)
        live.assert_not_called()
        self.empty_slot()

    def test_unlanded_promotion_blocks_single_even_at_queue_head(self):
        heat, promo = self.pair(self.issue, self.key)
        other = str(uuid4())
        _, prior = self.pair(other, self.fixture(other, 2))
        self.change(SetDependencies, action='set_deps', node_id=promo, generation=1, after=[heat, prior])
        if self.fleet.read().plan.ready[0] != self.key:
            self.fail('Fixture is not the Fleet head')
        self.rejected()

    def test_priority_disagreement_does_not_reserve(self):
        self.pair(self.issue, self.key)
        other = str(uuid4())
        _, promo = self.pair(other, self.fixture(other, 2))
        self.change(SetPolicy, action='set_policy', node_id=promo, generation=1, priority=10, no_pack=True)
        if TrainBoard(self.root).assembly()['batches'][0]['cars'][0]['source_run_id'] == self.key:
            self.fail('Expected divergent plans')
        self.rejected()

    def test_board_edit_during_live_check_loses_reservation_cas(self):
        pair = self.pair(self.issue, self.key)
        rev = self.prepare()
        with (patch.object(dispatch, 'check_dispatch_live', side_effect=lambda *_: self.block(*pair)) as live,
              self.denied()):
            self.reserve(rev)
        live.assert_called_once()
        if self.fleet.read().revision != rev:
            self.fail('Expected a board-only race')
        self.empty_slot()

    def test_legacy_empty_board_cannot_race_first_declaration(self):
        rev = self.prepare()
        with (patch.object(dispatch, 'check_dispatch_live', side_effect=lambda *_: self.declare(self.issue)),
              self.denied()):
            self.reserve(rev)
        self.empty_slot()

    def test_single_preparation_refuses_blocked_before_git_or_cache(self):
        self.block(*self.pair(self.issue, self.key))
        with patch.object(pack_service, 'source_repository', side_effect=AssertionError) as lookup, self.denied():
            pack_service.pack_local(self.root, self.fleet, 1, (self.key,), background=True)
        lookup.assert_not_called()

    def test_unrelated_legacy_retains_queue_rules(self):
        self.declare(str(uuid4()))
        with patch.object(dispatch, 'check_dispatch_live') as live:
            row = self.reserve(self.prepare())
        live.assert_called_once()
        if row['pack_id'] != _PACK:
            self.fail('Unrelated legacy source blocked')

    def test_unbound_same_issue_cannot_be_treated_as_legacy(self):
        self.declare(self.issue)
        self.rejected()

    def test_heat_without_promotion_is_not_legacy(self):
        heat = self.declare(self.issue)
        self.change(BindDelivery, action='bind', node_id=heat, generation=1, run_id=self.key)
        self.rejected()

    def test_unknown_identity_is_not_legacy(self):
        self.declare(str(uuid4()))
        source = json.loads(self.path.read_bytes())
        source['decisions'] = []
        self.path.write_text(json.dumps(source), encoding='utf-8')
        self.rejected()

    def test_mismatched_bound_identity_is_not_legacy(self):
        self.pair(self.issue, self.key)
        source = json.loads(self.path.read_bytes())
        source['decisions'][0]['multica_binding']['issue_id'] = str(uuid4())
        self.path.write_text(json.dumps(source), encoding='utf-8')
        self.rejected()

    def test_changed_board_blocks_first_bind_not_readback_or_release(self):
        rev = self.prepare()
        with patch.object(dispatch, 'check_dispatch_live') as live:
            row = self.reserve(rev)
            self.declare(self.issue)
            if self.reserve(rev) != row:
                self.fail('Unexpected replay change')
        live.assert_called_once()
        with self.denied():
            self.index.bind(_TARGET, _PACK, 'a' * 32)
        if self.index.current(_TARGET) != row or self.index.release_unbound(_TARGET, _PACK, rev)['phase'] != 'released':
            self.fail('Expected exact unbound release')

    def test_exact_single_is_bindable_and_existing_owner_survives_edits(self):
        self.pair(self.issue, self.key)
        with patch.object(dispatch, 'check_dispatch_live'):
            self.reserve(self.prepare())
        owner = self.index.bind(_TARGET, _PACK, 'a' * 32)
        self.declare(str(uuid4()))
        if self.index.bind(_TARGET, _PACK, 'a' * 32) != owner:
            self.fail('Existing owner changed')

    def test_lost_identity_during_live_probe(self):
        self.pair(self.issue, self.key)
        rev = self.prepare()
        with patch.object(dispatch, 'check_dispatch_live', side_effect=lambda *_: self.path.unlink()), self.denied():
            self.reserve(rev)
        self.empty_slot()

    def test_preview_does_not_change_policy_fence(self):
        self.pair(self.issue, self.key)
        rev = self.prepare()

        def preview(*_):
            plan = TrainBoard(self.root).assembly()
            batch = plan['batches'][0]
            pins = [{k: item[k] for k in ('node_id', 'generation')} for item in batch['cars']]
            self.change(AssemblyPreview, action='preview', plan_id=batch['plan_id'], ordered_nodes=pins,
                        expected_target_epoch=plan['target_epoch'])

        with patch.object(dispatch, 'check_dispatch_live', side_effect=preview) as live:
            self.reserve(rev)
        live.assert_called_once()
        self.index.bind(_TARGET, _PACK, 'a' * 32)

    def test_storage_rejects_missing_or_stale_fence(self):
        self.pair(self.issue, self.key)
        rev = self.prepare()
        manifest = self.index.pack(_PACK) or {}
        with self.denied():
            self.index.dispatch(_TARGET, rev, manifest)
        with self.denied():
            self.index.dispatch_single(_TARGET, rev, manifest, board_edit=0)
        self.empty_slot()

    def test_same_head_different_batch_boundary_is_not_a_single(self):
        second = str(uuid4())
        _, promo = self.pair(self.issue, self.key)
        self.pair(second, self.fixture(second, 2))
        self.change(SetPolicy, action='set_policy', node_id=promo, generation=1, priority=0, no_pack=True)
        if self.fleet.read().plan.batches[0] != (self.key, f'{2:032x}'):
            self.fail('Expected Fleet pair versus board singleton')
        self.rejected()
