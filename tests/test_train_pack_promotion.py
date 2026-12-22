"""Installed native Pack to isolated promotion. No live issue, provider or remote write."""

import json
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

import test_train_actions_await as fixture

from evolis.connectors.git.workspace import WorkspaceError
from evolis.connectors.multica.multica_intake import binding
from evolis.core.assets.asset_install import CAPABILITIES
from evolis.core.await_engine import AwaitStore
from evolis.core.checkout import BUILTIN_ACCEPTANCE, Checkout
from evolis.core.session_binding import Caller, SessionBinding
from evolis.core.session_entry import EntryPlan
from evolis.core.task_tools import dispatch_task_tool
from evolis.storage.train_queue import QueueChanged
from evolis.train import handoff, promotion
from evolis.workflows.merge_train import dispatch
from evolis.workflows.release_promote import release_promotion as release
from evolis.workflows.release_promote import train_binding

__all__: list[str] = []
_TASK = 'prepare-promote'


class NativePromotionTests(TestCase):
    def setUp(self):
        pack = fixture.PackAwaitTests('test_durable_first_attempt_restart_and_exact_gate_checkout')
        self.addCleanup(pack.doCleanups)
        pack.setUp()
        self.pack = pack
        pack.green_handoff()
        write = pack.local(handoff.WRITE)
        read = pack.local(handoff.READ)
        if not pack.close_pack(read)['accepted']:
            self.fail(read)
        self.key = write['handoff']['pack_id']
        self.root = pack.root
        self.active = dispatch.reserve_dispatch(self.root, pack.fleet, pack.fleet.read().revision, self.key)
        self.anchor = pack.ids[-1]
        self.issue = binding(pack.service.store.read(self.anchor)) or {}

    def session(self, issue):
        # Single, four-car and seven-car fixtures also use this entry planner without setUp.
        issue = dict(issue, roles={'reviewer': {'agent_id': str(uuid4())}})
        scope = dict(tracker='multica', repository=release.EVOLIS_REPO, issue=issue, promotion_source_run=self.anchor)
        entry = EntryPlan(release.WORKFLOW, 'isolated promotion', scope, (self.pack.repo, self.root / 'promotion'))
        service = SessionBinding(self.root, entry_planner=Mock(return_value=entry))
        caller = Caller(uuid4().hex, uuid4().hex)
        args = dict(workflow_name=release.WORKFLOW, issue_url=issue['issue_id'], source_run_id=self.anchor)
        service.run(caller, args, CAPABILITIES, human_issue=True)
        checkout = Checkout(service, BUILTIN_ACCEPTANCE)
        if not checkout.submit(caller, _TASK, 'claim')['accepted']:
            self.fail('Could not claim fixture promotion')
        return service, caller, checkout

    def prepare(self, session):
        service, caller, _ = session
        args = dict(target='develop', train_pack_id=self.key)
        return dispatch_task_tool(service, caller, _TASK, release.PREPARE, args)

    def test_bind_one_owner_and_deny_stale_authorization(self):
        wrong = self.session(dict(self.issue, issue_id=str(uuid4())))
        if 'error' not in self.prepare(wrong) or self.pack.index.current('develop') != self.active:
            self.fail('Foreign issue took a reservation')
        session = self.session(self.issue)
        reply = self.prepare(session)
        if not reply.get('ready'):
            self.fail(reply)
        service, caller, checkout = session
        run = service.bound_run(caller)
        row = self.pack.index.current('develop') or {}
        if (row['promotion_run_id'] != run['run_id'] or reply['train']['native']['anchor'] != self.anchor
                or reply['train']['native']['manifest_digest'] != self.active['manifest_digest']):
            self.fail('Wrong promotion binding')
        retry = self.prepare(session)
        if retry.get('train') != reply['train'] or self.pack.index.current('develop') != row:
            self.fail('Repeat prepare changed ownership')
        if 'error' not in self.prepare(self.session(self.issue)) or self.pack.index.current('develop') != row:
            self.fail('Competing promotion stole the candidate')
        result = checkout.submit(caller, _TASK, 'success', {'call_id': retry['call_id']})
        if not result['accepted']:
            self.fail(result)
        self.check_approval_scope(service, caller, checkout, reply)
        self.check_revocation(service, caller, reply)

    def check_revocation(self, service, caller, reply):
        authorize = Mock()
        _, guarded = train_binding.guard_train_claim(self.root, service.bound_run(caller), reply, authorize)
        key = 'push:' + reply['train']['head_sha']
        guarded(reserve=True, write_key=key)
        authorize.assert_called_once_with(reserve=True, write_key=key, push_scope=promotion.publish_scope(reply))
        authorize.reset_mock()
        with patch.object(AwaitStore, 'retirement', return_value=('cancelled', 1)):
            try:
                guarded()
            except ValueError:
                authorize.assert_not_called()
            else:
                self.fail('Retired journal permitted authorization')
        card = self.root / 'task' / 'train-pack-gate.yaml'
        card.write_bytes(card.read_bytes().replace(b'title: ', b'title: changed-'))
        try:
            guarded()
        except ValueError:
            authorize.assert_not_called()
        else:
            self.fail('Changed definition did not invalidate the prepared guard')

    def check_approval_scope(self, service, caller, checkout, reply):
        task = 'verify-promote'
        if not checkout.submit(caller, task, 'claim')['accepted']:
            self.fail('Promotion did not unlock verification')
        snapshot = service.bound_run(caller)
        facts = dict(reply, head_sha=self.active['head_sha'], tree_sha=self.active['tree_sha'])
        native = facts['train']['native']
        with patch.object(release.time, 'time', return_value=100.0):
            offer = release.approval(snapshot, 'publish', facts)
            if not offer or self.key not in offer['clarify']['questions'][0]['question']:
                self.fail('No visible approval scope')
            if offer['authorization']['scope']['train']['native'] != native:
                self.fail('Missing Pack provenance in approval')
            self.check_changed_offer(snapshot, facts, offer)
            merge = train_binding.train_approval_scope(facts, 'merge')
            if merge['train']['native'] != native or merge['rollback_on_failed_fixed_tag_smoke'] != 'create_draft_only':
                self.fail('Merge scope lost its provenance or broadened rollback rights')

    def check_changed_offer(self, snapshot, facts, offer):
        task = 'verify-promote'
        identity = dict(task_name=task, claim_id=snapshot['control']['claims'][task]['claim_id'],
                        binding_id=snapshot['control']['binding']['binding_id'])
        # Synthetic, in-memory policy unit test only. Never commit an answer to a Run.
        events = [dict(kind='task_tool_finished', tool_name=release.VERIFY, status='ok', call_id='offer',
                       result=offer, **identity),
                  dict(kind='interaction_result', development_approval='offer', approved_at=100.0,
                       stop_revision=snapshot['control'].get('stop_revision'), **identity)]
        sample = dict(snapshot, decisions=[*snapshot['decisions'], *events])
        if release.approval(sample, 'publish', facts) is not None:
            self.fail('Exact control case failed')
        changed_base = 'a' * 40 if facts['base_sha'] != 'a' * 40 else 'b' * 40
        if release.approval(sample, 'publish', dict(facts, base_sha=changed_base)) is None:
            self.fail('An old publication approval survived a new train base')
        for field in ('anchor', 'readback_digest', 'manifest_digest', 'selection_digest', 'trigger_id'):
            changed = dict(facts['train']['native'], **{field: 'changed'})
            altered = dict(facts, train=dict(facts['train'], native=changed))
            if release.approval(sample, 'publish', altered) is None:
                self.fail('Stale approval applied to ' + field)

    def test_new_slot_cannot_replace_completed_receipt(self):
        session = self.session(self.issue)
        verify = dispatch.verify_reservation

        def race(*args):
            stamp = verify(*args)
            if not self.prepare(session).get('ready'):
                self.fail('Binding failed')
            return stamp

        with patch.object(dispatch, 'verify_reservation', race):
            try:
                dispatch.reserve_dispatch(self.root, self.pack.fleet, self.active['queue_revision'], self.key)
            except QueueChanged:
                pass
            else:
                self.fail('Stale unbound response returned after concurrent binding')
        owner = self.pack.index.current('develop') or {}
        smoke = dict(merge_sha='b' * 40, tree_sha=owner['tree_sha'], fixed_tag=owner['version'], status='passed')
        self.pack.fleet.finish_dispatch(owner, smoke)
        before = self.check_receipt('completed', owner)
        rev = self.pack.fleet.read().revision
        replacement = 'e' * 32
        self.pack.index.record_pack(replacement, dict(pack_id=replacement, target='develop', queue_revision=rev,
                                                       sources=[dict(run_id='a' * 32)]))
        manifest = self.pack.index.pack(replacement) or {}
        edit = self.pack.fleet.storage.snapshot()['board']['last_edit']
        self.pack.index.dispatch_single('develop', rev, manifest, board_edit=edit)
        if self.check_receipt('completed', owner) != before or before['merge_sha'] != smoke['merge_sha']:
            self.fail('Replacement changed the completed receipt')

    def test_lost_binding_reply_and_failed_smoke_readback(self):
        session = self.session(self.issue)
        with patch.object(train_binding, '_switch', side_effect=WorkspaceError('interrupted')):
            if self.prepare(session).get('error') != 'interrupted':
                self.fail('Lost-response fixture did not stop after binding')
        owner = self.pack.index.current('develop') or {}
        if owner.get('promotion_run_id') != session[0].bound_run(session[1])['run_id']:
            self.fail('Owner lost after interrupt')
        self.check_receipt('promotion_bound', owner)
        if not self.prepare(session).get('ready') or self.pack.index.current('develop') != owner:
            self.fail('Owner did not recover idempotently')
        smoke = dict(merge_sha='b' * 40, tree_sha=owner['tree_sha'], fixed_tag=owner['version'], status='failed')
        self.pack.fleet.finish_dispatch(owner, smoke)
        failed = self.check_receipt('post_smoke_failed', owner)
        if failed['merge_sha'] != smoke['merge_sha'] or not self.pack.fleet.read().state.paused:
            self.fail('Failed installation was not fenced')
        if 'error' not in self.prepare(session):
            self.fail('Failed dispatch reclaimed')
        current = self.pack.index.current('develop') or {}
        self.pack.fleet.recover_dispatch(current, current['queue_revision'], {'merge_sha': 'c' * 40})
        recovery = self.check_receipt('rollback_reconciled', owner)
        if recovery['rollback_merge_sha'] != 'c' * 40 or recovery['smoke_status'] != 'failed':
            self.fail('Rollback erased failed installation')

    def check_receipt(self, status, owner):
        op = owner['operation_id']
        detail = self.pack.fetch('assembly/' + op)
        receipt = detail['dispatch_receipt']
        if (detail != self.pack.cli('assembly', 'selection', op) or receipt['status'] != status
                or receipt['promotion_run_id'] != owner['promotion_run_id'] or receipt['pack_id'] != self.key
                or {'binding_id', 'claim_id', 'pack_checkout', 'push_scope', 'approval_ref'} & receipt.keys()):
            self.fail('Non-exact or private dispatch receipt')
        return receipt

    def test_released_receipt_survives_a_new_slot(self):
        rev = self.active['queue_revision']
        self.pack.index.release_unbound('develop', self.key, rev)
        op = self.active['operation_id']
        before = self.pack.fetch('assembly/' + op)['dispatch_receipt']
        replacement = 'e' * 32
        self.pack.index.record_pack(replacement, dict(pack_id=replacement, target='develop', queue_revision=rev + 1,
                                                       sources=[dict(run_id='a' * 32)]))
        edit = self.pack.fleet.storage.snapshot()['board']['last_edit']
        self.pack.index.dispatch_single('develop', rev + 1, self.pack.index.pack(replacement) or {}, board_edit=edit)
        if (before['status'] != 'released' or before['promotion_run_id'] is not None
                or self.pack.cli('assembly', 'selection', op)['dispatch_receipt'] != before):
            self.fail('Released receipt lost or credited to another slot')

    def test_non_anchor_connection_drift_before_prepare_refuses_owner(self):
        session = self.session(self.issue)
        path = self.root / 'evolis' / 'runs' / self.pack.ids[0] / 'run.json'
        source = json.loads(path.read_bytes())
        source['decisions'][0]['multica_binding']['connection_fingerprint'] = 'changed'
        path.write_text(json.dumps(source), encoding='utf-8')
        result = self.prepare(session)
        if result.get('error') != 'unverified_native_promotion' or self.pack.index.current('develop') != self.active:
            self.fail('Rebound non-anchor source was not rejected: ' + str(result.get('error')))

    def test_definition_changes_during_live_check_refuse_owner(self):
        session = self.session(self.issue)
        check = dispatch.check_dispatch_live

        def changed(*args):
            check(*args)
            card = self.root / 'task' / 'release-prepare-promote.yaml'
            card.write_bytes(card.read_bytes().replace(b'title: ', b'title: changed-'))

        with patch.object(dispatch, 'check_dispatch_live', changed):
            result = self.prepare(session)
        if result.get('error') != 'unverified_native_promotion' or self.pack.index.current('develop') != self.active:
            self.fail(result)
