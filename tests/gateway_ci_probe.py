"""Opt-in public GET probe, not discovered by unittest. No real promotion or host write.

Use a merged PR to distinguish historical green CI from current Ready authority.
A temporary Run starts with a fixture wait. The production release observer must
report pr_no_longer_ready, not ci_passed. Hermes is a local WebSocket test peer.
"""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import test_gateway_delivery as delivery
import test_promotion_await as promotion

from evolis.connectors.github.ci_observer import GitHubCIObserver, GitHubReadError
from evolis.connectors.github.release_observer import ReleaseObserver
from evolis.core.await_engine import AwaitEngine, AwaitSpec, AwaitStore
from evolis.gateway import GitHubRead

HEAD = '75b03b7493de7bbb1674851efeb768c5775f2c66'
BASE = 'd10640911581ac99f95edc52bae1c0d7fda9e21a'
READ = GitHubRead(GitHubReadError)


class PublicRead(unittest.TestCase):
    def test_historical_ci_passed_and_outbox_reopened(self):
        with TemporaryDirectory() as tmp:
            journal = AwaitStore.for_profile(Path(tmp))
            engine = AwaitEngine(journal, {'github_ci': GitHubCIObserver(READ)})
            target = dict(repository=promotion.REPO, pr_number='225', head_sha=HEAD, run_id='49091742140')
            result = engine.trigger(AwaitSpec('historical', 'github_ci', target, timeout=60))
            if not result.readback or result.readback.cause != 'ci_passed':
                self.fail(f'Historical CI not confirmed: {result.readback} {result.errors}')
            if [w.readback for w in AwaitStore(journal.path).pending_wakes()] != [result.readback]:
                self.fail('Missing durable GitHub readback')


class ClosedPull(delivery.LoopbackTests):
    def setUp(self):
        with (patch.object(promotion, 'PR', 225), patch.object(promotion, 'HEAD', HEAD),
              patch.object(promotion, 'BASE', BASE)):
            super().setUp()

    def test_closed_pr_refusal_reaches_original_turn_once(self):
        with patch('evolis.adapters.hermes.promotion_await.ReleaseObserver',
                   side_effect=lambda kind: ReleaseObserver(kind, READ)):
            self.case.external.sweep()
        journal = AwaitStore.for_profile(self.case.root)
        result = journal.read(self.key)
        if not result.readback or result.readback.cause != 'pr_no_longer_ready':
            self.fail(f'Expected a closed PR, got {result.readback} {result.errors}')
        self.check_peer('ADMITTED', 'pr_no_longer_ready')


if __name__ == '__main__':
    suite = unittest.TestSuite([PublicRead('test_historical_ci_passed_and_outbox_reopened'),
                                ClosedPull('test_closed_pr_refusal_reaches_original_turn_once')])
    raise SystemExit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())
