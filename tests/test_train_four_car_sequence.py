"""Follow a single four-delivery history through Await, promotion and terminal recovery."""

from unittest import TestCase
from unittest.mock import patch

import test_train_pack_promotion as promotion
import train_four_car_fixture as sequence
from test_merge_train_flow import git

from evolis.connectors.git.workspace import WorkspaceError
from evolis.connectors.multica.multica_intake import binding
from evolis.core.await_engine import AwaitStore
from evolis.train import handoff
from evolis.workflows.merge_train import dispatch
from evolis.workflows.release_promote import train_binding

__all__: list[str] = []


class FourCarSequenceTests(TestCase):
    session = promotion.NativePromotionTests.session
    prepare = promotion.NativePromotionTests.prepare
    check_receipt = promotion.NativePromotionTests.check_receipt
    check_approval_scope = promotion.NativePromotionTests.check_approval_scope
    check_changed_offer = promotion.NativePromotionTests.check_changed_offer

    def setUp(self):
        self.pack = sequence.FourCarPack()
        self.addCleanup(self.pack.doCleanups)
        self.pack.setUp()
        self.pack.check_rebuild()
        self.root = self.pack.root
        self.anchor = self.pack.ids[2]
        self.issue = binding(self.pack.service.store.read(self.anchor)) or {}

    def await_recovery(self):
        pack = self.pack
        # The provider accepted the fixture request but the response was lost.
        def lost(*args):
            pack.send(*args)
            raise TimeoutError

        pack.port.dispatch.side_effect = lost
        start = pack.now
        if 'error' not in pack.start_pack() or 'error' not in pack.start_pack():
            self.fail('Unknown provider state was credited')
        pack.port.lookup.return_value = pack.response
        pack.now += 20
        op = pack.arm()
        if op['started_at'] != start or op['target']['source_id'] != pack.trigger:
            self.fail('Recovery renewed the deadline or changed the trigger')
        pack.host.close()
        pack.host = pack.new_host()
        pack.host.sweep()
        pack.consume()
        state = AwaitStore.for_profile(self.root).read(op['operation_id'])
        if not state.readback or state.readback.outcome != 'passed':
            self.fail('Fresh provider result not committed after restart')
        reply = pack.gate()
        proof = reply['gate']
        if (proof['status'] != 'passed' or proof['pin']['actions_run_id'] != pack.response['workflow_run_id']
                or proof['job_ids'] != {'integration': pack.job['id']} or not pack.finish(reply)):
            self.fail('Missing the exact new CI result')
        pack.open_handoff(pack.diagnose(reply, green=True))

    def reserve_pair(self):
        pack = self.pack
        result = pack.local(handoff.WRITE)
        confirmed = pack.local(handoff.READ)
        if (confirmed['handoff'] != result['handoff'] or not pack.close_pack(confirmed)['accepted']
                or pack.index.current('develop')):
            self.fail('Handoff failed or dispatched implicitly')
        self.key = result['handoff']['pack_id']
        rev = pack.fleet.read().revision
        reserved = dispatch.reserve_dispatch(self.root, pack.fleet, rev, self.key)
        if (reserved['operation_id'] != pack.request['operation_id'] or reserved['pack_run_id'] != pack.key
                or reserved['base_sha'] != pack.new_base or reserved['head_sha'] != pack.original['head_sha']
                or [src['run_id'] for src in reserved['sources']] != pack.ids[1:3]):
            self.fail('Reservation did not bind the rebuilt pair')
        receipt = pack.fetch('assembly/' + reserved['operation_id'])['dispatch_receipt']
        if receipt['status'] != 'reserved' or receipt['promotion_run_id'] is not None:
            self.fail('The reservation does not itself own a promotion')
        self.active = reserved

    def bind(self, *, interrupt):
        session = self.session(self.issue)
        service, caller, checkout = session
        if interrupt:
            with patch.object(train_binding, '_switch', side_effect=WorkspaceError('interrupted')):
                if self.prepare(session).get('error') != 'interrupted':
                    self.fail('Interrupted binding was not surfaced')
            bound = self.pack.index.current('develop')
            if not bound or bound['promotion_run_id'] != service.bound_run(caller)['run_id']:
                self.fail('The first owner was lost')
            if 'error' not in self.prepare(self.session(self.issue)) or self.pack.index.current('develop') != bound:
                self.fail('A second promotion replaced the interrupted owner')
        reply = self.prepare(session)
        owner = self.pack.index.current('develop') or {}
        if (not reply.get('ready') or reply['base_sha'] != self.pack.new_base
                or owner['promotion_run_id'] != service.bound_run(caller)['run_id']
                or reply['train']['native']['manifest_digest'] != owner['manifest_digest']):
            self.fail('Wrong promotion owner or base')
        self.check_receipt('promotion_bound', owner)
        decision = checkout.submit(caller, 'prepare-promote', 'success', {'call_id': reply['call_id']})
        if not decision['accepted']:
            self.fail(decision)
        # In-memory approval scope control only; no approval is submitted to the Run.
        self.check_approval_scope(service, caller, checkout, reply)
        return owner

    def land_pair(self, owner, status):
        repo = self.pack.repo
        git(repo, 'merge', '--squash', owner['head_sha'])
        git(repo, 'commit', '-m', 'Fixture pair landing')
        head = git(repo, 'rev-parse', 'HEAD')
        if git(repo, 'rev-parse', 'HEAD^{tree}') != owner['tree_sha']:
            self.fail('The fixture landing tree changed')
        smoke = dict(status=status, tree_sha=owner['tree_sha'], fixed_tag=owner['version'], merge_sha=head)
        first = self.pack.fleet.finish_dispatch(owner, smoke)
        if first['smoke'] != smoke:
            self.fail('Unexpected terminal receipt')
        return head

    def test_new_pair_ci_and_promotion_complete_without_replacing_history(self):
        pack = self.pack
        pack.green_handoff()
        self.reserve_pair()
        owner = self.bind(interrupt=False)
        head = self.land_pair(owner, 'passed')
        receipt = self.check_receipt('completed', owner)
        queue = pack.fleet.read()
        if (receipt['merge_sha'] != head or receipt['source_run_ids'] != pack.ids[1:3]
                or queue.state.paused or queue.plan.ready or pack.index.current('develop')
                or {n.run_id for n in queue.state.nodes if n.status == 'landed'} != set(pack.ids)):
            self.fail('Four deliveries did not retire exactly once')
        pack.check_history()

    def test_lost_ci_and_binding_responses_then_smoke_failure_and_rollback(self):
        pack = self.pack
        self.await_recovery()
        self.reserve_pair()
        owner = self.bind(interrupt=True)
        head = self.land_pair(owner, 'failed')
        failed = self.check_receipt('post_smoke_failed', owner)
        if failed['merge_sha'] != head or not pack.fleet.read().state.paused:
            self.fail('Smoke failure did not close admission')
        active = pack.index.current('develop') or {}
        git(pack.repo, 'revert', '--no-edit', head)
        rollback = git(pack.repo, 'rev-parse', 'HEAD')
        if git(pack.repo, 'rev-parse', 'HEAD^{tree}') != git(pack.repo, 'rev-parse', pack.new_base + '^{tree}'):
            self.fail('Rollback must retain the first and fourth landings')
        pack.fleet.recover_dispatch(active, active['queue_revision'], {'merge_sha': rollback})
        receipt = self.check_receipt('rollback_reconciled', owner)
        queue = pack.fleet.read()
        if (not queue.state.paused or pack.index.current('develop') or receipt['merge_sha'] != head
                or receipt['smoke_status'] != 'failed' or receipt['rollback_merge_sha'] != rollback
                or {n.run_id for n in queue.state.nodes if n.status == 'landed'} != {pack.ids[0], pack.last}
                or {n.run_id for n in queue.state.nodes if n.status == 'ejected'} != set(pack.ids[1:3])):
            self.fail('Recovery credited failed sources or resumed the queue')
        pack.check_history()
