"""Old clients and stale local packs cannot start new multi-car work."""

import asyncio
from unittest.mock import AsyncMock, Mock, patch

import test_dashboard_api_runtime as runtime
import test_merge_train_surfaces as surfaces
from test_train_admission import car

from evolis.storage.database import Database
from evolis.storage.train_dispatch import DispatchIndex
from evolis.storage.train_queue import QueueStorage
from evolis.surfaces.daemon import train_worker
from evolis.workflows.merge_train.dispatch import LandingBlocked
from evolis.workflows.merge_train.fleet import Fleet
from evolis.workflows.merge_train.pack_service import pack_local
from evolis.workflows.merge_train.queue import RunNode
from evolis.workflows.release_promote.train_binding import prepare_selected

__all__: list[str] = []

_A, _B, _C, _PACK, _OWNER = (key * 32 for key in 'abcde')
_REQUIRED = 'native_pack_required'


class NativeBoundaryTests(surfaces.discovery.DashboardHTTPCase):
    browser_site = runtime.CombinedDashboardTests.browser_site
    cli = surfaces.TrainSurfaceTests.cli

    def setUp(self):
        super().setUp()
        db = Database.for_profile(self.root)
        self.fleet = Fleet(QueueStorage(db, 'develop'))
        self.index = DispatchIndex(db)
        for pos, key in enumerate((_A, _B, _C)):
            self.fleet.add(pos, RunNode(key, car(pos + 1), status='completed', no_pack=pos == 0))
        site = self.browser_site(self.root, True)
        self.url = site + '/api/v1/profiles/default/train/'
        self.headers = {'Origin': site.removesuffix(runtime.MOUNT), 'Cookie': 'operator=fixture',
                        'Sec-Fetch-Site': 'same-origin', 'X-Evolis-CSRF': self.server.run_action_token}

    def legacy(self, *, survivor=False):
        ids = [_A] if survivor else [_A, _B]
        self.index.record_pack(_PACK, {
            'pack_id': _PACK, 'target': 'develop', 'queue_revision': 3, 'version': '0.3.32',
            'sources': [{'run_id': key} for key in ids], 'ejected': [_C] if survivor else [],
            'base_sha': '1' * 40, 'tree_sha': '2' * 40, 'head_sha': '3' * 40,
        })
        manifest = self.index.pack(_PACK)
        if manifest is None:
            self.fail('missing legacy manifest')
        return manifest

    def test_cli_http_and_direct_multi_car_preparation_stop_before_io(self):
        with patch('evolis.workflows.merge_train.pack_service.source_repository',
                   side_effect=ValueError('source probe reached')) as lookup:
            payload = {'revision': 3, 'run_ids': [_B, _C]}
            self.assertEqual(runtime.post_json(self.url + 'pack', payload, self.headers | {'X-Evolis-CSRF': ''})[0], 403)
            status, result = runtime.post_json(self.url + 'pack', payload, self.headers)
            self.assertEqual((status, result['message']), (409, _REQUIRED))
            self.assertEqual(self.cli('pack', '--revision', '3', _B, _C), (1, {'error': _REQUIRED}))
            for background in (True, False):
                with self.assertRaisesRegex(LandingBlocked, _REQUIRED):
                    pack_local(self.root, self.fleet, 3, (_B, _C), background=background)
            lookup.assert_not_called()
        self.assertEqual(self.fleet.read().revision, 3)
        self.assertIsNone(self.index.current('develop'))
        self.assertFalse((self.root / 'evolis' / 'train' / 'packs').exists())

    def test_daemon_does_not_schedule_unowned_tail_even_with_a_clear_queue(self):
        self.assertEqual(self.fleet.read().plan.batches, ((_A,), (_B, _C)))
        with (patch.object(train_worker, 'Thread') as thread,
              patch.object(train_worker, 'check_batch', return_value='1' * 40) as probe,
              patch.object(train_worker, 'asyncio', to_thread=asyncio.to_thread,
                           sleep=AsyncMock(side_effect=asyncio.CancelledError)),
              self.assertRaises(asyncio.CancelledError)):
            asyncio.run(train_worker.prepack_loop(self.root))
        probe.assert_not_called()
        thread.assert_not_called()
        self.assertEqual(self.fleet.read().revision, 3)

    def test_old_cached_manifest_cannot_reserve_via_cli_or_http(self):
        self.legacy()
        with patch('evolis.workflows.merge_train.dispatch.check_dispatch_live') as live:
            status, result = runtime.post_json(self.url + 'dispatch', {'revision': 3, 'pack_id': _PACK}, self.headers)
            self.assertEqual(status, 409)
            self.assertEqual(result['message'], _REQUIRED)
            self.assertEqual(self.cli('dispatch', _PACK, '--revision', '3'), (1, {'error': _REQUIRED}))
            live.assert_not_called()
        self.assertIsNone(self.index.current('develop'))

    def test_ejected_legacy_pack_is_not_a_native_single_car_delivery(self):
        self.legacy(survivor=True)
        with patch('evolis.workflows.merge_train.dispatch.check_dispatch_live') as live:
            self.assertEqual(self.cli('dispatch', _PACK, '--revision', '3'), (1, {'error': _REQUIRED}))
            live.assert_not_called()
        self.assertIsNone(self.index.current('develop'))

    def test_unclaimed_old_reservation_cannot_bind_but_can_be_retired(self):
        booked = self.index.dispatch('develop', 3, self.legacy())
        authorize = Mock(side_effect=AssertionError('unexpected authorization'))
        with (patch('evolis.workflows.merge_train.dispatch.check_dispatch_live') as live,
              self.assertRaisesRegex(ValueError, _REQUIRED)):
            prepare_selected(self.root, {'target': 'develop', 'train_pack_id': _PACK},
                             (self.root, _OWNER, _A, authorize), Mock())
        live.assert_not_called()
        authorize.assert_not_called()
        self.assertEqual(self.index.current('develop'), booked)
        self.assertEqual(self.cli('dispatch', _PACK, '--revision', '3'), (1, {'error': _REQUIRED}))
        self.index.release_unbound('develop', _PACK, 3)
        self.assertIsNone(self.index.current('develop'))

    def test_foreign_owner_rejected_before_authorize_or_network(self):
        self.index.dispatch('develop', 3, self.legacy())
        bound = self.index.bind('develop', _PACK, _OWNER)
        authorize = Mock()
        with (patch('evolis.workflows.merge_train.dispatch.check_dispatch_live') as live,
              self.assertRaisesRegex(ValueError, 'already belongs')):
            prepare_selected(self.root, {'target': 'develop', 'train_pack_id': _PACK},
                             (self.root, 'f' * 32, _A, authorize), Mock())
        live.assert_not_called()
        authorize.assert_not_called()
        self.assertEqual(self.index.current('develop'), bound)

    def test_recovery_reads_exact_old_owner_without_rebuilding_or_rebinding(self):
        self.index.dispatch('develop', 3, self.legacy())
        bound = self.index.bind('develop', _PACK, _OWNER)
        with patch.object(train_worker, 'live_train_base', return_value='f' * 40) as live:
            self.assertEqual(train_worker._job(self.root, self.fleet, self.fleet.read()), ((), ''))
            live.assert_not_called()
        code, receipt = self.cli('dispatch', _PACK, '--revision', '3')
        self.assertEqual(code, 0, receipt)
        self.assertEqual(receipt['run_ids'], [_A, _B])
        self.assertEqual(self.index.current('develop'), bound)
