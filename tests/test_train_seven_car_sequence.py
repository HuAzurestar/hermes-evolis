"""Two seven-source schedules and a failed shared promotion, each in one disposable Profile."""

from unittest import TestCase

import test_train_four_car_sequence as four
import test_train_pack_promotion as promotion
import train_seven_car_fixture as scenario
from test_merge_train_flow import git
from train_seven_car_fixture import sources

from evolis.connectors.multica.multica_intake import binding
from evolis.train import handoff
from evolis.workflows.merge_train import dispatch

__all__: list[str] = []


class SevenCarSequenceTests(TestCase):
    session = promotion.NativePromotionTests.session
    prepare = promotion.NativePromotionTests.prepare
    check_receipt = promotion.NativePromotionTests.check_receipt
    land_pair = four.FourCarSequenceTests.land_pair

    def start(self, *, separate=False):
        self.pack = scenario.SevenPack()
        self.pack.separate = separate
        self.addCleanup(self.pack.doCleanups)
        self.pack.setUp()
        self.root = self.pack.root
        self.history = {}

    def reserve(self, letters):
        pack = self.pack
        if self.history:
            pack.next_pair()
        keys = sources(letters)
        record = pack.assembly['assembly']
        if ([row['source_run_id'] for row in record['merges']] != keys
                or pack.original['base_sha'] != git(pack.repo, 'rev-parse', 'develop')
                or pack.request['ordered_source_run_ids'] != keys):
            self.fail('Wrong assembly order or base')
        pack.green_handoff()
        write = pack.local(handoff.WRITE)
        read = pack.local(handoff.READ)
        if (read['handoff'] != write['handoff'] or not pack.close_pack(read)['accepted']
                or pack.index.current('develop')):
            self.fail('Expected an undispatched green Pack')
        self.key = read['handoff']['pack_id']
        active = dispatch.reserve_dispatch(self.root, pack.fleet, pack.fleet.read().revision, self.key)
        if (active['operation_id'] != pack.request['operation_id'] or active['pack_run_id'] != pack.key
                or active['head_sha'] != record['head_sha'] or active.get('promotion_run_id')
                or [item['run_id'] for item in active['sources']] != keys):
            self.fail('Wrong reservation')
        pack.port.dispatch.assert_called_once()
        pack.deliver.assert_called_once()
        if letters == 'BE':
            pack.waiting('B')

    def bind_pair(self, letters):
        self.reserve(letters)
        pack = self.pack
        keys = sources(letters)
        self.anchor = keys[-1]
        issue = binding(pack.service.store.read(self.anchor)) or {}
        session = self.session(issue)
        service, caller, checkout = session
        reply = self.prepare(session)
        if not reply.get('ready'):
            self.fail(reply)
        owner = pack.index.current('develop') or {}
        if (owner['promotion_run_id'] != service.bound_run(caller)['run_id']
                or reply['train']['native']['manifest_digest'] != owner['manifest_digest']
                or [s['run_id'] for s in reply['train']['sources']] != keys):
            self.fail('Promotion changed the ordered source set')
        self.check_receipt('promotion_bound', owner)
        if not checkout.submit(caller, 'prepare-promote', 'success', {'call_id': reply['call_id']})['accepted']:
            self.fail('Promotion preparation not committed')
        if letters == 'BE':
            pack.waiting('B')
        pack.check_writeback()
        return owner

    def finish_pair(self, letters):
        owner = self.bind_pair(letters)
        head = self.land_pair(owner, 'passed')
        receipt = self.check_receipt('completed', owner)
        if (receipt['source_run_ids'] != sources(letters) or receipt['merge_sha'] != head
                or receipt['smoke_status'] != 'passed' or receipt['operation_id'] in self.history):
            self.fail('Non-unique or incomplete landing receipt')
        self.history[receipt['operation_id']] = receipt
        self.pack.credit(letters, owner, head)

    def finish_queue(self, groups):
        pack = self.pack
        pack.expect_batches('CD', 'FG')
        self.finish_pair('CD')
        pack.expect_batches('FG')
        self.finish_pair('FG')
        queue = pack.fleet.read()
        if (queue.state.paused or queue.plan.ready or pack.index.current('develop')
                or pack.fetch('assembly')['batches'] or set(pack.landings) != set(sources('ABCDEFG'))):
            self.fail('Seven-source queue did not retire')
        owners = {}
        for key, (owner, head) in pack.landings.items():
            owners.setdefault((owner, head), []).append(key)
            number = int(key, 16)
            if git(pack.repo, 'show', f'develop:change-{number}') != str(number):
                self.fail('Source missing from landed Git history')
        if list(owners.values()) != [sources(group) for group in groups]:
            self.fail('Wrong per-source promotion writeback')
        for field in ('pack_run_id', 'pack_id', 'promotion_run_id', 'merge_sha'):
            if len({row[field] for row in self.history.values()}) != len(self.history):
                self.fail('Shared identity escaped its own pair: ' + field)
        for operation, receipt in self.history.items():
            if pack.fetch('assembly/' + operation)['dispatch_receipt'] != receipt:
                self.fail('Later dispatch replaced the historical pair')

    def test_shared_be_unlocks_fg_then_cd_and_fg_keep_distinct_owners(self):
        self.start()
        self.finish_pair('BE')
        self.pack.admit_waiters()
        self.finish_queue(['A', 'BE', 'CD', 'FG'])

    def test_e_alone_does_not_delay_fg_or_change_cd(self):
        self.start(separate=True)
        self.finish_queue(['A', 'B', 'E', 'CD', 'FG'])

    def test_failed_be_and_reconciled_rollback_never_unlock_fg(self):
        self.start()
        pack = self.pack
        owner = self.bind_pair('BE')
        head = self.land_pair(owner, 'failed')
        failed = self.check_receipt('post_smoke_failed', owner)
        if failed['merge_sha'] != head or not pack.fleet.read().state.paused:
            self.fail('Failed smoke did not stop admission')
        pack.waiting('B')
        pack.check_writeback()
        active = pack.index.current('develop') or {}
        git(pack.repo, 'revert', '--no-edit', head)
        rollback = git(pack.repo, 'rev-parse', 'HEAD')
        if git(pack.repo, 'rev-parse', 'HEAD^{tree}') != git(pack.repo, 'rev-parse', owner['base_sha'] + '^{tree}'):
            self.fail('Rollback changed the preceding A landing')
        pack.fleet.recover_dispatch(active, active['queue_revision'], {'merge_sha': rollback})
        receipt = self.check_receipt('rollback_reconciled', owner)
        queue = pack.fleet.read()
        if (not queue.state.paused or receipt['rollback_merge_sha'] != rollback or pack.index.current('develop')
                or {n.run_id for n in queue.state.nodes if n.status == 'ejected'} != set(sources('BE'))
                or list(queue.plan.ready) != sources('CD')):
            self.fail('Failed batch affected an unrelated source')
        pack.waiting('B')
        pack.check_writeback()
        # Even without the global pause, the missing landing must still block F/G.
        pack.fleet.set_pause(queue.revision, paused=False)
        pack.waiting('B')
        pack.expect_batches('CD')
        pack.check_writeback()
