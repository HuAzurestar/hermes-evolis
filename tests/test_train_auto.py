"""Exercise durable transitions across fresh worker instances with isolated native boundaries."""
import asyncio
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

import test_fleet_control as fixtures
import test_train_actions_plan as plans
import test_train_pack_intake as intake

from evolis.adapters.hermes.train_prompt import train_prompt
from evolis.storage.state import save_run
from evolis.storage.train_dispatch import DispatchIndex
from evolis.storage.train_fleet import FleetStore
from evolis.storage.train_queue import QueueStorage
from evolis.surfaces.daemon import train_auto as auto, train_worker
from evolis.workflows.merge_train.fleet import Fleet

__all__: list[str] = []


class AutomaticTests(TestCase):
    setUpFixture = fixtures.FleetControlTests.setUp
    add = fixtures.FleetControlTests.add
    send = fixtures.FleetControlTests.send
    view = fixtures.FleetControlTests.view
    running = fixtures.FleetControlTests.running

    def setUp(self):
        self.setUpFixture()
        self.store = FleetStore(self.db)
        self.gateway = Mock()
        self.gateway.create_handoff_session.return_value = dict(status='ready', session_id='test')
        self.gateway.submit_train.return_value = dict(status='scheduled')
        self.admit = Mock(return_value='a' * 40)
        self.runs = Mock()
        self.runs.read.return_value = dict(task_states={'land': 'B'})
        for name, mock in dict(GatewayBridge=Mock(return_value=self.gateway), check_batch=self.admit,
                               binding=Mock(return_value={'issue_url': 'https://example.org/issue'}),
                               RunStore=Mock(return_value=self.runs), reserve_dispatch=self.reserve,
                               pack_local=self.single).items():
            hook = patch.object(auto, name, mock)
            self.addCleanup(hook.stop)
            hook.start()

    def record(self, key, **data):
        with self.db.connect() as conn, conn:
            self.assertTrue(save_run(conn, dict(run_id=key, **data)))

    def single(self, *_args, **_kwargs):
        return SimpleNamespace(pack_id=uuid4().hex, preparation=SimpleNamespace(result=SimpleNamespace(candidate=True)))

    def reserve(self, root, fleet, revision, pack_id):
        job = self.store.automatic()
        old = DispatchIndex(self.db).last_dispatch('develop') or {}
        self.record('train-dispatch:develop', revision=old.get('revision', -1) + 1,
                    target='develop', phase='pending_promotion', pack_id=pack_id,
                    queue_revision=revision, version='0.3.74', sources=[dict(run_id=k) for k in job['ids']])

    def tick(self, count=1):
        for _ in range(count):
            auto.advance_train(self.root, Fleet(QueueStorage(self.db, 'develop')), set())
        return self.store.automatic()

    def land(self):
        active = DispatchIndex(self.db).last_dispatch('develop')
        active.update(promotion_run_id=uuid4().hex, revision=active['revision'] + 1)
        self.record(active.pop('run_id'), **active)
        self.tick(2)
        fleet = Fleet(QueueStorage(self.db, 'develop'))
        fleet.finish_dispatch(DispatchIndex(self.db).last_dispatch('develop'),
                              dict(status='passed', merge_sha='b' * 40, fixed_tag='0.3.74'))
        self.assertEqual(self.tick()['stage'], 'landed')

    def test_paused_and_lost_response_never_resend(self):
        t = self.send(fixtures._change('pause', self.running('1'), reason='hold'))
        self.assertFalse(self.tick(3))
        self.send(fixtures._change('resume', t))
        self.gateway.submit_train.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.tick(4)
        self.assertEqual(self.tick(4)['admission'], 'unknown')
        self.gateway.submit_train.assert_called_once()
        self.assertIn('train_pack_id', train_prompt(**self.gateway.submit_train.call_args.kwargs))

    def test_failed_owner_releases_only_before_write_intent(self):
        self.running('1')
        self.tick(4)
        active = DispatchIndex(self.db).last_dispatch('develop')
        active.update(promotion_run_id=uuid4().hex, revision=active['revision'] + 1, head_sha='a' * 40)
        self.record(active.pop('run_id'), **active)
        self.tick()
        run = dict(task_states={'land': 'F'}, definition=dict(id=auto.PROMOTE),
                   decisions=[dict(kind='delivery_write_intent', tool_name='evolis_land_promote')])
        with patch('evolis.workflows.merge_train.dispatch.RunStore', return_value=self.runs):
            self.runs.read.return_value = run
            with self.assertRaises(auto.QueueChanged):
                self.tick()
            run['decisions'] = []
            self.assertEqual(self.tick(4)['stage'], 'failed')
        self.gateway.submit_train.assert_called_once()

    def test_restart_pause_and_target_serialization(self):
        self.running('1')
        self.running('2')
        job = self.tick(6)
        self.assertEqual(job['stage'], 'promotion')
        self.gateway.submit_train.assert_called_once()
        owner = next(t for t in self.view() if t['train_id'] == job['train_id'])
        self.send(fixtures._change('pause', owner, reason='wait'))
        self.land()
        self.admit.return_value = 'c' * 40
        other = self.tick(5)
        self.assertNotEqual(other['train_id'], job['train_id'])
        self.assertEqual(other['base'], 'c' * 40)
        self.assertEqual(self.gateway.submit_train.call_count, 2)

    def test_pack_handoff_and_second_batch(self):
        t = self.send(fixtures._change('create', name='batch', target='develop'))
        t = self.add(self.add(self.add(t, 1), 2), 3, no_pack=True)
        self.send(fixtures._change('resume', t))
        op = uuid4().hex
        with patch.object(auto, '_preview', return_value=dict(operation_id=op)):
            job = self.tick(5)
        self.assertEqual(job['stage'], 'pack')
        self.assertEqual(len(job['ids']), 2)
        pack = uuid4().hex
        self.record('train-selection:' + op, revision=0,
                    selection=dict(ordered_source_run_ids=job['ids'], pack_run_id=pack))
        self.runs.read.return_value = dict(definition=dict(id=auto.WORKFLOW), task_states={'pack': 'S'})
        self.record('train-handoff:' + pack, revision=0, operation_id=op, pack_id=uuid4().hex)
        self.assertEqual(self.tick(4)['stage'], 'promotion')
        self.runs.read.return_value = dict(task_states={'land': 'B'})
        self.land()
        self.admit.return_value = 'c' * 40
        self.assertEqual(self.tick(5)['ids'], [f'{3:032x}'])
        self.assertEqual([c.kwargs['workflow'] for c in self.gateway.submit_train.call_args_list],
                         [auto.WORKFLOW, auto.PROMOTE, auto.PROMOTE])


class NamedSources:
    source_numbers = ()

    def preview(self):
        # Unlike the manual intake fixture the worker must declare and bind its own board nodes.
        send = fixtures.FleetControlTests.send
        train = send(self, fixtures._change('create', name='自动', target='develop'))
        for i in range(1, self.count + 1):
            with patch.object(Fleet, 'add') as legacy:
                key = self.fixture(str(uuid4()), i)
            self.ids.append(key)
            with patch('evolis.surfaces.train_control.resolve', return_value=legacy.call_args.args[1]):
                train = send(self, fixtures._change('add', train, run_id=key, version='a' * 64))
        self.owner = train['train_id']
        send(self, fixtures._change('resume', train))
        return {}


class NativeIntakeTests(NamedSources, intake.PackFixture):
    count = 2

    def test_worker_preview_claim_and_native_readback(self):
        gateway = Mock()
        gateway.create_handoff_session.return_value = dict(status='ready', session_id='test')
        gateway.submit_train.return_value = dict(status='scheduled')
        watched = set()
        with patch.object(auto, 'GatewayBridge', return_value=gateway), patch.object(auto, 'check_batch',
                                                                                     return_value=self.base):
            for _ in range(4):
                auto.advance_train(self.root, self.fleet, watched)
            gateway.submit_train.assert_called_once()
            self.assertIn('operation_id', train_prompt(**gateway.submit_train.call_args.kwargs))
            request = gateway.submit_train.call_args.kwargs['request']
            self.assertEqual(request['ordered_source_run_ids'], self.ids)
            owner, invoke, accept = self.session()
            result = invoke(request)
            self.assertTrue(accept(result['call_id'])['accepted'])
            auto.advance_train(self.root, self.fleet, watched)
            store = FleetStore(self.fleet.storage.database)
            self.assertEqual(store.automatic()['pack_run_id'], owner)
            rows, history = store.overview(10)
            self.assertEqual([r.train_id for r in rows if r.automatic], [self.owner])
            self.assertEqual(history[self.owner][0]['action'], 'auto_pack')


class SingleNativeTests(NamedSources, plans.PlanFixture):
    count = 1

    def test_single_freezes_and_reserves_without_accepting_approval(self):
        gateway = Mock()
        gateway.create_handoff_session.return_value = dict(status='ready', session_id='test')
        async def exercise():
            loop = asyncio.get_running_loop()
            admitted = asyncio.Event()

            def submit(*_args, **_kwargs):
                loop.call_soon_threadsafe(admitted.set)
                return dict(status='scheduled')

            gateway.submit_train.side_effect = submit
            worker = asyncio.create_task(train_worker.prepack_loop(self.root))
            try:
                await asyncio.wait_for(admitted.wait(), 30)
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

        with patch.object(auto, 'GatewayBridge', return_value=gateway):
            asyncio.run(exercise())
            auto.advance_train(self.root, self.fleet, set())
        gateway.submit_train.assert_called_once()
        request = gateway.submit_train.call_args.kwargs['request']
        self.assertEqual(request['source_run_id'], self.ids[0])
        active = DispatchIndex(self.fleet.storage.database).current('develop')
        self.assertEqual(active['phase'], 'pending_promotion')
        self.assertEqual(active['pack_id'], request['train_pack_id'])
        self.assertIsNone(active.get('promotion_run_id'))
