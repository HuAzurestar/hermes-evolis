"""Two concurrent batches on disposable Git and SQLite; no GitHub writes or live approvals.

Hot-70..73 map to the numbered fixture's A..D. GitHub transport and source
receipts are fixtures. Pack, promotion preparation and local commits are real.
"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import test_train_four_car_sequence as four
import test_train_pack_promotion as promotion
import train_parallel_fixture as fixture
from test_merge_train_flow import git

from evolis.connectors.multica.multica_intake import binding
from evolis.storage.database import Database
from evolis.storage.train_dispatch import DispatchIndex
from evolis.storage.train_queue import QueueChanged, QueueStorage
from evolis.surfaces.daemon.train_worker import TailRecheck, prepack_loop
from evolis.surfaces.train_board import TrainBoard
from evolis.train import handoff
from evolis.workflows.merge_train import dispatch
from evolis.workflows.merge_train.fleet import Fleet

__all__: list[str] = []


def _equal(actual, expected):
    if actual != expected:
        raise AssertionError((actual, expected))


class ParallelPairsTests(TestCase):
    session = promotion.NativePromotionTests.session
    prepare = promotion.NativePromotionTests.prepare
    check_receipt = promotion.NativePromotionTests.check_receipt
    check_approval_scope = promotion.NativePromotionTests.check_approval_scope
    check_changed_offer = promotion.NativePromotionTests.check_changed_offer
    bind = four.FourCarSequenceTests.bind
    land_pair = four.FourCarSequenceTests.land_pair

    def setUp(self):
        self.pack = fixture.TwoPairs()
        self.addCleanup(self.pack.doCleanups)
        self.pack.setUp()
        self.root = self.pack.root

    def dispatch_pair(self, ids):
        pack = self.pack
        _equal(pack.request['ordered_source_run_ids'], ids)
        pack.green_handoff()
        write = pack.local(handoff.WRITE)
        read = pack.local(handoff.READ)
        _equal(read['handoff'], write['handoff'])
        _equal(pack.close_pack(read)['accepted'], True)
        self.key = read['handoff']['pack_id']
        self.active = dispatch.reserve_dispatch(self.root, pack.fleet, pack.fleet.read().revision, self.key)
        _equal([s['run_id'] for s in self.active['sources']], ids)
        self.anchor = ids[-1]
        self.issue = binding(pack.service.store.read(self.anchor)) or {}
        pack.port.dispatch.assert_called_once()
        pack.new_base = git(pack.repo, 'rev-parse', 'develop')
        return self.bind(interrupt=False)

    def reopen(self):
        db = Database.for_profile(self.root)
        self.pack.index = DispatchIndex(db)
        self.pack.fleet = Fleet(QueueStorage(db, 'develop'))

    async def check_worker(self):
        loop = asyncio.get_running_loop()
        observed = loop.create_future()
        original = TailRecheck.inspect

        def record(check, *args):
            original(check, *args)
            if check.checked and not observed.done():
                loop.call_soon_threadsafe(observed.set_result, check.checked)

        with patch.object(TailRecheck, 'inspect', record):
            task = asyncio.create_task(prepack_loop(self.root))
            try:
                return await asyncio.wait_for(observed, timeout=15)
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    def test_pk701_in_flight_while_pk702_assembles_then_revalidates(self):
        pack = self.pack
        front, tail = pack.ids[:2], pack.ids[2:]
        first = self.dispatch_pair(front)
        draft = pack.post(dict(action='create', idempotency_key=str(uuid4()), expected_revision=0,
                               name='Phase II', target='develop'), 'fleet')
        sibling, = TrainBoard.fleet(self.root, train_id=draft['train_id'])['trains']
        _equal((sibling['paused'], sibling['target_busy'], sibling['dispatch_receipt']), (True, True, None))
        _equal(TrainBoard.fleet(self.root, train_id='default-develop')['trains'][0]['dispatch_receipt'],
               self.check_receipt('promotion_bound', first))
        pack.next_pair()
        _equal(pack.request['ordered_source_run_ids'], tail)
        old = pack.original
        _equal(old['base_sha'], first['base_sha'])
        self.reopen()
        _equal(pack.index.current('develop'), first)
        _equal(pack.plan()['plan'], old)
        _equal(pack.fetch('assembly/' + old['operation_id'])['dispatch_receipt'], None)
        head = self.land_pair(first, 'passed')
        receipt = self.check_receipt('completed', first)
        _equal(receipt['merge_sha'], head)
        _equal('error' in pack.plan(), True)
        _equal(pack.fetch('assembly/' + old['operation_id'])['stale'], True)
        pack.port.dispatch.assert_not_called()
        self.reopen()
        pack.expect_batches('CD')
        before = pack.fleet.storage.snapshot()
        # The synchronous Chromium harness runs its own event loop in the caller thread.
        with ThreadPoolExecutor(max_workers=1) as pool:
            checked = pool.submit(asyncio.run, self.check_worker()).result()
        _equal(checked, (old['operation_id'], before['revision'], head))
        _equal(pack.fleet.storage.snapshot(), before)
        pack.next_pair()
        _equal(pack.original['base_sha'], head)
        for field in ('operation_id', 'pack_run_id', 'assembly_call_id', 'trigger_id', 'tree_sha'):
            _equal(pack.original[field] != old[field], True)
        second = self.dispatch_pair(tail)
        _equal(second['promotion_run_id'] != first['promotion_run_id'], True)
        _equal(second['version'] != first['version'], True)
        self.replay(first)
        _equal(pack.index.current('develop'), second)
        last = self.land_pair(second, 'passed')
        self.reopen()
        self.replay(second)
        _equal(self.check_receipt('completed', second)['merge_sha'], last)
        _equal(pack.fetch('assembly/' + first['operation_id'])['dispatch_receipt'], receipt)
        _equal(pack.index.current('develop'), None)
        _equal(git(pack.repo, 'rev-parse', 'develop'), last)
        _equal(pack.fleet.read().plan.ready, ())
        train, = TrainBoard.fleet(self.root, train_id='default-develop')['trains']
        other, = TrainBoard.fleet(self.root, train_id=draft['train_id'])['trains']
        _equal(other, dict(sibling, target_busy=False))
        _equal([n['landing_sha'] for n in train['nodes']], [head, head, last, last])
        _equal(train['dispatch_receipt'], self.check_receipt('completed', second))

    def replay(self, owner):
        pack = self.pack
        before = pack.fleet.read()
        saved = pack.index.outcome(owner['pack_id'])
        if not saved:
            self.fail('No durable outcome')
        smoke = saved['smoke']
        _equal(pack.fleet.finish_dispatch(owner, smoke), saved)
        for changed, result in ((owner, dict(smoke, merge_sha='0' * 40)),
                                (dict(owner, revision=owner['revision'] + 1), smoke),
                                (dict(owner, sources=owner['sources'][::-1]), smoke)):
            try:
                pack.fleet.finish_dispatch(changed, result)
            except QueueChanged:
                continue
            self.fail('Replayed a different dispatch or smoke')
        _equal(pack.fleet.read(), before)
