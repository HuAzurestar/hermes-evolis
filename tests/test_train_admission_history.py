"""Git-backed admission fences before insertion, worker launch, cache use and retries."""

import asyncio
from unittest.mock import AsyncMock, patch

import test_dashboard_api_runtime as runtime
import test_merge_train_reconciliation as history

from evolis.surfaces.daemon import train_worker
from evolis.workflows.merge_train.queue import RunNode

__all__: list[str] = []

_RUN = history._RUN
_BRANCH = history._BRANCH
_TAG = history._TAG
_PIN = 'evolis.workflows.merge_train.sources.release_promotion.pin_heat'
_SERVICE = 'evolis.workflows.merge_train.pack_service'


class AdmissionHistoryTests(history.ReconciliationFixture):

    def squash(self):
        history._git(self.repo, 'merge', '--squash', _BRANCH)
        history._git(self.repo, 'commit', '-m', 'Independent squash')
        return self.resolve_ref('refs/heads/develop')

    def test_squash_refused_by_http_and_cli_before_queue_insert(self):
        self.fleet.remove(1, _RUN)
        landed = self.squash()
        site = self.browser_site(self.root, True)
        headers = {'Origin': site.removesuffix(runtime.MOUNT), 'Cookie': 'operator=fixture',
                   'Sec-Fetch-Site': 'same-origin', 'X-Evolis-CSRF': self.server.run_action_token}
        with patch(_PIN, return_value=(self.source, _TAG)):
            status, error = runtime.post_json(site + '/api/v1/profiles/default/train/graph', {
                'revision': 2, 'action': 'add', 'run_id': _RUN,
            }, headers)
            self.assertEqual(status, 409, error)
            self.assertIn(landed, error['message'])
            self.assertEqual(self.cli('graph', 'add', _RUN, '--revision', '2'), (1, {'error': error['message']}))
        self.assertEqual(self.fleet.read().revision, 2)
        self.assertEqual(self.fleet.read().state.nodes, ())

    def test_pending_completion_does_not_requeue_an_ancestor(self):
        self.fleet.remove(1, _RUN)
        self.fleet.add(2, RunNode(_RUN, None))
        history._git(self.repo, 'merge', '--ff-only', _BRANCH)
        with patch(_PIN, return_value=(self.source, _TAG)):
            observed = train_worker._refresh(self.root, self.fleet)
        self.assertEqual(observed.revision, 3)
        self.assertEqual(observed.plan.ready, ())
        self.assertEqual(observed.deferred, ())
        self.assertIsNone(self.fleet.read().state.nodes[0].car)

    def test_new_disjoint_delivery_still_admits(self):
        self.fleet.remove(1, _RUN)
        with patch(_PIN, return_value=(self.source, _TAG)):
            code, result = self.cli('graph', 'add', _RUN, '--revision', '2')
        self.assertEqual(code, 0, result)
        self.assertEqual(self.fleet.read().plan.ready, (_RUN,))

    def test_existing_squash_never_starts_speculative_thread_or_uses_cache(self):
        landed = self.squash()
        with (patch.object(train_worker, '_job', return_value=((_RUN,), landed)),
              patch.object(train_worker, 'Thread') as thread,
              patch.object(train_worker, 'asyncio', to_thread=asyncio.to_thread,
                           sleep=AsyncMock(side_effect=asyncio.CancelledError)),
              self.assertLogs(train_worker.__name__, level='WARNING') as logs,
              self.assertRaises(asyncio.CancelledError)):
            asyncio.run(train_worker.prepack_loop(self.root))
        self.assertIn('held for source or target reconciliation', logs.output[0])
        thread.assert_not_called()
        with (patch(_SERVICE + '._cached_pack') as cached, patch(_SERVICE + '.LocalPackGate') as gate):
            code, result = self.cli('pack', '--revision', '1', _RUN)
        self.assertEqual(code, 1)
        self.assertIn(landed, result['error'])
        cached.assert_not_called()
        gate.assert_not_called()
        self.assertIsNone(self.index.current('develop'))
        self.assertEqual(self.fleet.read().revision, 1)
        self.assertIsNone(self.fleet.read().state.nodes[0].external_landing)

    def test_target_moves_between_check_and_build_retry_sees_landing(self):
        landed = self.squash()
        bases = iter((self.base, self.base, landed, landed))
        self.remote_read.side_effect = lambda ref: next(bases) if ref == 'refs/heads/develop' else self.resolve_ref(ref)
        with (patch(_SERVICE + '.TrainJournal.begin') as begin,
              patch(_SERVICE + '.GitHubTrainVcs.create_worktree') as create):
            code, result = self.cli('pack', '--revision', '1', _RUN)
        self.assertEqual(code, 1)
        self.assertIn(landed, result['error'])
        begin.assert_not_called()
        create.assert_not_called()
        self.assertEqual(self.fleet.read().revision, 1)

    def test_target_movement_during_registration_writes_nothing(self):
        self.fleet.remove(1, _RUN)
        moved = history._commit(self.repo, 'independent.txt', 'other delivery')
        bases = iter((self.base, moved))
        self.remote_read.side_effect = lambda ref: next(bases) if ref == 'refs/heads/develop' else self.resolve_ref(ref)
        with patch(_PIN, return_value=(self.source, _TAG)):
            code, result = self.cli('graph', 'add', _RUN, '--revision', '2')
        self.assertEqual(code, 1)
        self.assertIn('advanced during admission', result['error'])
        self.assertEqual(self.fleet.read().revision, 2)
        self.assertEqual(self.fleet.read().state.nodes, ())

    def test_ambiguous_overlap_and_moved_tag_fail_closed(self):
        history._commit(self.repo, 'change.txt', 'different change')
        with patch(_SERVICE + '.LocalPackGate') as gate:
            for reason in ('overlapping_history', 'delivery_identity_changed'):
                code, result = self.cli('pack', '--revision', '1', _RUN)
                self.assertEqual(code, 1)
                self.assertIn(reason, result['error'])
                history._git(self.repo, 'tag', '-f', _TAG, self.base)
        gate.assert_not_called()
        self.assertEqual(self.fleet.read().revision, 1)
