"""Develop singles have an assembly receipt but cannot publish on its strength."""

from contextlib import contextmanager
from unittest.mock import Mock, patch
from uuid import uuid4

import test_train_actions_plan as fixture
import test_train_pack_promotion as promotion

from evolis.connectors.git.workspace import WorkspaceError
from evolis.connectors.multica.multica_intake import binding
from evolis.core.task_tools import dispatch_task_tool
from evolis.storage.state import load_run
from evolis.storage.train_dispatch import DispatchIndex, QueueChanged
from evolis.train import single
from evolis.workflows.merge_train import dispatch, pack_service
from evolis.workflows.release_promote import release_promotion as release
from evolis.workflows.release_promote import train_binding

__all__: list[str] = []


@contextmanager
def denied(error, message, *, exact=False):
    try:
        yield
    except error as exc:
        matches = str(exc) == message if exact else message in str(exc)
        if not matches:
            raise
        return
    raise AssertionError('Missing rejection: ' + message)


class SinglePreparationTests(fixture.PlanFixture):
    source_numbers = (1,)

    def setUp(self):
        super().setUp()
        self.anchor = self.ids[0]
        self.rev = self.fleet.read().revision
        self.index = DispatchIndex(self.fleet.storage.database)
        self.card = self.root / 'task' / 'release-verify-promote.yaml'
        guard = patch.object(pack_service, 'LocalPackGate', side_effect=AssertionError('installation attempted'))
        guard.start()
        self.addCleanup(guard.stop)

    def assemble_one(self):
        receipt = self.post(dict(revision=self.rev, run_ids=self.ids), 'pack')
        if receipt['preparation'] != single.PENDING:
            self.fail("Unexpected result: receipt['preparation']")
        if receipt['status'] != 'prepared':
            self.fail("Unexpected result: receipt['status']")
        if receipt['accepted'] != self.ids:
            self.fail("Unexpected result: receipt['accepted']")
        return receipt['pack_id']

    def test_no_install_no_test_credit_and_cache_revalidation(self):
        key = self.assemble_one()
        if self.cli('pack', '--revision', str(self.rev), self.anchor)['pack_id'] != key:
            self.fail('CLI did not reuse the exact HTTP assembly')
        with self.fleet.storage.database.connect() as conn:
            journal = load_run(conn, 'merge-train:' + key) or {}
        probe, = journal['details']['probes']
        if probe['status'] != single.PENDING:
            self.fail("Unexpected result: probe['status']")
        if 'report' in probe:
            self.fail("Unexpected result: 'report'")
        if self.index.current('develop') is not None:
            self.fail("Unexpected result: self.index.current('develop')")
        row = self.index.pack(key) or {}
        del row['single']
        with patch.object(DispatchIndex, 'latest_pack', return_value=row):
            other = pack_service.pack_local(self.root, self.fleet, self.rev, (self.anchor,), background=True)
        if other.pack_id == key:
            self.fail('Unexpected result: other.pack_id')
        if self.fleet.read().revision != self.rev:
            self.fail('Unexpected result: self.fleet.read().revision')

    def test_missing_or_changed_proof_never_reserves(self):
        key = self.assemble_one()
        original = self.index.pack(key) or {}
        for field in ('single', 'tree_sha', 'version'):
            row = dict(original, pack_id=uuid4().hex)
            row['single'] = single.seal(row, single.policy(self.root))
            if field == 'single':
                del row[field]
            else:
                row[field] = 'changed'
            self.index.record_pack(row['pack_id'], row)
            with denied(QueueChanged, 'fresh_single_assembly_required'):
                dispatch.reserve_dispatch(self.root, self.fleet, self.rev, row['pack_id'])
        if self.index.current('develop') is not None:
            self.fail("Unexpected result: self.index.current('develop')")

    def test_no_verification_tool_blocks_cache_and_dispatch(self):
        key = self.assemble_one()
        self.card.write_bytes(self.card.read_bytes().replace(b'evolis_verify_promote', b'other_tool'))
        with patch.object(DispatchIndex, 'latest_pack', side_effect=AssertionError('cache read')) as cached:
            with denied(QueueChanged, 'promotion_definition_changed', exact=True):
                pack_service.pack_local(self.root, self.fleet, self.rev, (self.anchor,))
            cached.assert_not_called()
        with denied(QueueChanged, 'promotion_verification_unavailable', exact=True):
            dispatch.reserve_dispatch(self.root, self.fleet, self.rev, key)
        if self.index.last_dispatch('develop') is not None:
            self.fail('Rejected single wrote a dispatch slot')

    def test_issue_bound_claim_cannot_publish_without_its_own_suite(self):
        key = self.assemble_one()
        receipt = self.cli('dispatch', '--revision', str(self.rev), key)
        if receipt['preparation'] != single.PENDING:
            self.fail("Unexpected result: receipt['preparation']")
        if receipt['dispatch_receipt'] is not None:
            self.fail("Unexpected result: receipt['dispatch_receipt']")
        session = promotion.NativePromotionTests('test_bind_one_owner_and_deny_stale_authorization')
        session.root, session.pack, session.anchor, session.key = self.root, Mock(repo=self.repo), self.anchor, key
        issue = binding(self.service.store.read(self.anchor)) or {}
        context = session.session(issue)
        service, caller, checkout = context
        run = service.bound_run(caller)
        fallback = Mock(side_effect=AssertionError('legacy promotion bypass'))
        with denied(WorkspaceError, 'train_pack_id'):
            train_binding.prepare_selected(self.repo, dict(target='develop'),
                                           (self.root, run['run_id'], self.anchor, Mock()), fallback)
        reply = session.prepare(context)
        if not reply.get('ready'):
            self.fail(reply)
        if reply['train']['single']['promotion_run_id'] != run['run_id']:
            self.fail("Unexpected result: reply['train']['single']['promotion_run_id']")
        if reply['train']['single']['stage'] != single.PENDING:
            self.fail("Unexpected result: reply['train']['single']['stage']")
        result = checkout.submit(caller, 'prepare-promote', 'success', {'call_id': reply['call_id']})
        if not result['accepted']:
            self.fail(result)
        if not checkout.submit(caller, 'verify-promote', 'claim')['accepted']:
            self.fail('Preparation did not unlock promotion verification')
        with patch.object(release, 'publish_draft', side_effect=AssertionError('unverified publish')) as publish:
            blocked = dispatch_task_tool(service, caller, 'verify-promote', release.VERIFY, {'publish': True})
            if 'error' not in blocked:
                self.fail("Unexpected result: 'error'")
            publish.assert_not_called()
        self.card.write_bytes(self.card.read_bytes().replace(b'title: ', b'title: changed-'))
        with denied(WorkspaceError, 'changed_single_promotion'):
            train_binding.guard_train_claim(self.root, service.bound_run(caller), reply, Mock())
