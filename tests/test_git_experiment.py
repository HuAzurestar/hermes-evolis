from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from evolis.checkout import BUILTIN_ACCEPTANCE, Checkout
from evolis.git_experiment import PUBLISH, READ, _spec
from evolis.session_binding import Caller, ControlDenied, SessionBinding
from evolis.task_tools import TASK_TOOL_REGISTRY, dispatch_task_tool
from evolis.workflow import CapabilityRegistry
from evolis.workspace import _git, WorkspaceError


class GitExperimentTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        remote, repo, profile = (root / name for name in ('remote.git', 'fixture', 'profile'))
        subprocess.run(['git', 'init', '--bare', '-q', str(remote)], check=True)
        subprocess.run(['git', 'clone', '-q', str(remote), str(repo)], check=True)
        for key, value in {'user.name': 'Fixture', 'user.email': 'fixture@example.invalid',
                           'commit.gpgsign': 'false'}.items():
            _git(repo, 'config', key, value)
        _git(repo, 'commit', '--allow-empty', '-qm', 'fixture base')
        _git(repo, 'push', 'origin', 'HEAD')
        self.remote, self.repo = remote, repo
        shutil.copytree(Path(__file__).resolve().parents[1] / 'examples/github-experiment', profile)
        (profile / '.env').write_text('TEST_REPO_DIR=../fixture\nWORKSPACE_ROOT=../trees\n', encoding='ascii')
        remote_patch = patch('evolis.git_experiment.REPO', str(remote))
        remote_patch.start()
        self.addCleanup(remote_patch.stop)
        self.service = SessionBinding(profile)
        self.caller = Caller('main', 'test-route')
        self.checkout = Checkout(self.service, BUILTIN_ACCEPTANCE)
        self.run = self.service.run(self.caller, {'workflow_name': 'github-experiment'},
                                    CapabilityRegistry(TASK_TOOL_REGISTRY, BUILTIN_ACCEPTANCE))
        self.worktree = Path(self.run['workspace']['worktree'])
        self.branch, self.path, self.content = _spec(self.run['run_id'])

    def tool(self, task, name, **args):
        return dispatch_task_tool(self.service, self.caller, task, name, args)

    def check(self, task, action, result=None):
        if result is None:
            return self.checkout.submit(self.caller, task, action)
        fields = ('branch', 'head_sha', 'worktree' if task == 'A' else 'content')
        return self.checkout.submit(self.caller, task, action, metadata={key: result[key] for key in fields},
                                    evidence={'remote_file': {'kind': 'url', 'ref': result['url']}})

    def test_publish_and_independent_read(self):
        with self.assertRaises(ControlDenied):
            self.tool('A', PUBLISH)
        self.check('A', 'claim')
        with self.assertRaises(ControlDenied):
            self.tool('A', READ)
        a = self.tool('A', PUBLISH)
        self.assertNotIn('error', a)
        self.assertEqual(a['head_sha'], _git(self.remote, 'rev-parse', f'refs/heads/{self.branch}'))
        result_a = self.check('A', 'success', a)
        self.assertEqual(result_a['receipt']['task_states'], {'A': 'S', 'B': 'P'})
        with self.assertRaises(ControlDenied):
            self.tool('B', READ)
        self.check('B', 'claim')
        self.assertFalse(self.check('B', 'success', a)['accepted'])
        (self.worktree / self.path).write_text('local tampering', encoding='ascii')
        b = self.tool('B', READ)
        self.assertEqual(b['content'], self.content + '\n')
        self.assertEqual(b['head_sha'], a['head_sha'])
        self.assertFalse(self.check('B', 'success', {**b, 'content': 'invented'})['accepted'])
        result_b = self.check('B', 'success', b)
        self.assertEqual(result_b['receipt']['task_states'], {'B': 'S'})
        self.assertEqual(self.checkout.receipt(self.caller, 'B')['receipts'], [result_b['receipt']])
        self.assertEqual(_git(self.repo, 'rev-parse', 'HEAD'), self.run['workspace']['base_sha'])

    def test_failed_push_cannot_unlock_b(self):
        self.check('A', 'claim')
        def reject_push(cwd, *args):
            if args[0] == 'push':
                raise WorkspaceError('simulated push rejection')
            return _git(cwd, *args)
        with patch('evolis.git_experiment._git', side_effect=reject_push):
            self.assertIn('push rejection', self.tool('A', PUBLISH)['error'])
        bogus = {'branch': self.branch, 'head_sha': _git(self.worktree, 'rev-parse', 'HEAD'),
                 'worktree': str(self.worktree), 'url': 'https://example.com/not-a-receipt'}
        self.assertFalse(self.check('A', 'success', bogus)['accepted'])
        self.assertEqual(self.service.bound_run(self.caller)['task_states'], {'A': 'R', 'B': 'C'})

    def test_remote_mismatch_does_not_unlock_b(self):
        self.check('A', 'claim')
        a = self.tool('A', PUBLISH)
        _git(self.remote, 'update-ref', f'refs/heads/{self.branch}', self.run['workspace']['base_sha'])
        self.assertFalse(self.check('A', 'success', a)['accepted'])
        self.assertEqual(self.service.bound_run(self.caller)['task_states'], {'A': 'R', 'B': 'C'})

    def test_existing_branch_is_not_updated(self):
        base = self.run['workspace']['base_sha']
        _git(self.remote, 'update-ref', f'refs/heads/{self.branch}', base)
        self.check('A', 'claim')
        self.assertIn('push failed', self.tool('A', PUBLISH)['error'])
        self.assertEqual(_git(self.remote, 'rev-parse', f'refs/heads/{self.branch}'), base)
