import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from evolis.workflows.release_promote import train_rollback


class RollbackTest(TestCase):
    def test_train_owner_guard_loads_first_in_a_fresh_interpreter(self):
        script = (
            'from evolis.workflows.release_promote.train_binding import guard_train_claim; '
            'from evolis.workflows.release_promote.train_rollback import promotion_authorizers; '
            'assert callable(guard_train_claim) and callable(promotion_authorizers)'
        )
        result = subprocess.run([sys.executable, '-B', '-c', script], capture_output=True, timeout=20, check=False)
        self.assertEqual(result.returncode, 0, result.stderr.decode())

    def test_rollback_opens_one_draft_then_reads_back_without_authority(self):
        pack = 'c' * 32
        facts = {'train': {'pack_id': pack}, 'fixed_tag': '0.3.32', 'merge_sha': 'a' * 40}
        proposal = {'branch': f'release-promote-develop-revert-{pack}', 'base_sha': 'a' * 40, 'head_sha': 'b' * 40}
        authorized = Mock()
        tag = Mock(return_value=facts['merge_sha'])
        calls = []
        requests = []
        repo = {'full_name': train_rollback.REPO}
        scope = SimpleNamespace(branch=proposal['branch'], target='develop', base_sha=proposal['base_sha'],
                                head_sha=proposal['head_sha'])

        def transport(*_args, verify_draft):
            vcs = Mock()
            vcs.push_branch.side_effect = lambda *_a, **_k: (verify_draft(scope), calls.append('push'))

            def draft(_branch, target, _title, body, **_kw):
                verify_draft(scope)
                calls.append('draft')
                requests.append({'number': 42, 'state': 'open', 'draft': True, 'body': body,
                                 'head': {'sha': scope.head_sha, 'ref': scope.branch, 'repo': repo},
                                 'base': {'sha': scope.base_sha, 'ref': target, 'repo': repo}})

            vcs.open_pull_request.side_effect = draft
            return vcs

        def read(_cwd, path):
            return requests if '?' in path else requests[0]

        with (patch.object(train_rollback.gh, '_gh', side_effect=read),
              patch.object(train_rollback.gh, '_remote', return_value=None),
              patch.object(train_rollback, 'GitHubTrainVcs', side_effect=transport) as provider):
            args = (Path('.'), Path('.'), facts, proposal)
            blocked = train_rollback.rollback_draft(*args, (None, tag))
            assert blocked['state'] == 'rollback_draft_not_authorized'
            provider.assert_not_called()
            created = train_rollback.rollback_draft(*args, (authorized, tag))
            observed = train_rollback.rollback_draft(*args, (None, tag))
        assert observed == created
        assert observed['pr_url'].endswith('/pull/42')
        assert calls == ['push', 'draft']
        assert [call.kwargs['write_key'] for call in authorized.call_args_list if call.kwargs] == [
            'rollback-push:' + pack, 'rollback-draft:' + pack,
        ]
