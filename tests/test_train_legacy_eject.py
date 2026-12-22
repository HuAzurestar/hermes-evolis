"""Legacy eject must not supersede a native train decision, even at the same Fleet revision."""

from contextlib import contextmanager
from unittest.mock import patch
from uuid import uuid4

import test_merge_train_surfaces as surfaces
import test_train_board as board
import test_train_pack_intake as intake

from evolis.storage.train_dispatch import DispatchIndex, QueueChanged
from evolis.train.graph import HEAT, PROMOTE

__all__: list[str] = []


@contextmanager
def denied():
    try:
        yield
    except QueueChanged:
        return
    raise AssertionError('Legacy eject accepted a protected source')


class EjectTests(board.discovery.DashboardHTTPCase):
    browser_site = board.BoardTest.browser_site
    cli = surfaces.TrainSurfaceTests.cli
    fixture = board.BoardTest.fixture
    post = board.BoardTest.post
    fetch = board.BoardTest.fetch
    change = board.BoardTest.change
    intent = board.BoardTest.intent

    def setUp(self):
        super().setUp()
        for flow in (HEAT, PROMOTE):
            board.AssetManager(self.root).mutate('install', flow)
        self.site = self.browser_site(self.root, True)
        self.headers = {'Origin': self.site.removesuffix(board.runtime.MOUNT), 'Cookie': 'operator=fixture',
                        'Sec-Fetch-Site': 'same-origin', 'X-Evolis-CSRF': self.server.run_action_token}
        self.project = str(uuid4())
        self.fleet = board.Fleet(board.QueueStorage(board.Database.for_profile(self.root), 'develop'))
        self.issue = str(uuid4())
        self.key = self.fixture(self.issue, 1)

    def check_surfaces(self):
        before = self.fleet.storage.snapshot()
        self.post(dict(revision=1, run_id=self.key, confirm='eject'), 'eject', expected=409)
        code, reply = self.cli('eject', self.key, '--revision', '1', '--confirm', 'eject')
        if code != 1 or not reply.get('error') or self.fleet.storage.snapshot() != before:
            self.fail(reply)

    def test_same_issue_before_binding_and_bound_heat_without_promotion(self):
        heat = self.post(self.intent(self.issue))['resource_ref']
        self.check_surfaces()
        self.post(self.change('bind', node_id=heat, generation=1, run_id=self.key))
        self.check_surfaces()
        self.post(self.intent(self.issue, PROMOTE, [heat]))
        self.check_surfaces()

    def test_only_verified_unrelated_legacy_source_can_leave_a_mixed_board(self):
        self.post(self.intent(str(uuid4())))
        path = self.root / 'evolis' / 'runs' / self.key / 'run.json'
        original = path.read_bytes()
        path.unlink()
        self.check_surfaces()
        path.write_bytes(original)
        result = self.post(dict(revision=1, run_id=self.key, confirm='eject'), 'eject')
        if (result['revision'], result['blocked'][0]['reason']) != (2, 'ejected'):
            self.fail(result)
        self.post(dict(revision=1, run_id=self.key, confirm='eject'), 'eject', expected=409)

    def test_mixed_batch_is_atomic_in_both_modes(self):
        other = self.fixture(str(uuid4()), 2)
        self.post(self.intent(self.issue))
        before = self.fleet.storage.snapshot()
        for background in (False, True):
            with denied():
                self.fleet.eject_batch(2, (other, self.key), background=background)
        if self.fleet.storage.snapshot() != before:
            self.fail('Rejected batch partially ejected the legacy source')

    def test_board_declaration_after_fleet_read_wins_at_writer_lock(self):
        write = self.fleet.storage.write

        def race(*args, **kwargs):
            self.post(self.intent(self.issue))
            return write(*args, **kwargs)

        with patch.object(self.fleet.storage, 'write', side_effect=race) as writer, denied():
            self.fleet.eject(1, self.key)
        writer.assert_called_once()
        if self.fleet.read().revision != 1 or not self.fetch('dag')['nodes']:
            self.fail('The board edit should be the sole committed change')

    def test_unbound_and_bound_legacy_reservation_fence_manual_eject(self):
        index = DispatchIndex(self.fleet.storage.database)
        key = uuid4().hex
        index.record_pack(key, dict(pack_id=key, target='develop', queue_revision=1,
                                    version='0.3.32', sources=[dict(run_id=self.key)]))
        index.dispatch('develop', 1, index.pack(key) or {})
        self.check_surfaces()
        index.bind('develop', key, uuid4().hex)
        self.check_surfaces()


class NativeOwnerTests(intake.PackFixture):
    legacy_source = board.BoardTest.fixture

    def test_claim_and_triage_checkpoint_protect_the_revision_without_a_dispatch(self):
        legacy = self.legacy_source(str(uuid4()), 3, no_pack=True)
        request = self.preview()
        _, invoke, _ = self.session()
        result = invoke(request)
        if not result.get('ready'):
            self.fail(result)
        selection = result['selection']
        storage = self.fleet.storage
        before = storage.snapshot()
        with denied():
            self.fleet.eject(3, legacy)
        receipt = {k: selection[k] for k in ('pack_run_id', 'operation_id', 'base_sha')}
        receipt['status'] = 'conflict_for_triage'
        storage.checkpoint(selection, receipt)
        with denied():
            self.fleet.eject_batch(3, tuple(self.ids), background=True)
        if storage.snapshot() != before or before['dispatch']:
            self.fail('Eject changed the native selection fence')

    def test_frozen_tail_and_front_survive_manual_eject(self):
        index, owner, request = self.behind()
        _, invoke, _ = self.session()
        if not invoke(request).get('ready'):
            self.fail('Expected a frozen tail')
        before = self.fleet.storage.snapshot()
        for key in self.ids:
            with denied():
                self.fleet.eject(4, key)
        if self.fleet.storage.snapshot() != before or index.current('develop') != owner or not before['tail_holder']:
            self.fail('Legacy action disturbed the front or its frozen tail')
