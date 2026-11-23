import os
from pathlib import Path
import shutil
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
        self.set_up_fixture('sha1')

    def set_up_fixture(self, object_format):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.home = root / 'home'
        self.home.mkdir()
        remote, repo, profile = (root / name for name in ('remote.git', 'fixture', 'profile'))
        _git(root, 'init', '--bare', f'--object-format={object_format}', '-q', str(remote))
        _git(root, 'init', f'--object-format={object_format}', '-q', str(repo))
        _git(repo, 'remote', 'add', 'origin', str(remote))
        for key, value in {'user.name': 'Fixture', 'user.email': 'fixture@example.invalid',
                           'commit.gpgsign': 'false'}.items():
            _git(repo, 'config', key, value)
        _git(repo, 'commit', '--allow-empty', '-qm', 'fixture base')
        _git(repo, 'push', 'origin', 'HEAD:refs/heads/main')
        _git(remote, 'symbolic-ref', 'HEAD', 'refs/heads/main')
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

    def sha256_default(self):
        (self.home / '.gitconfig').write_text('[init]\n\tdefaultObjectFormat = sha256\n', encoding='ascii')
        return patch.dict(os.environ, HOME=str(self.home), XDG_CONFIG_HOME=str(self.home))

    def assert_publish_failure(self, response, phase, write_state, *, local_sha=None):
        expected = {'phase': phase, 'remote_write': write_state, 'branch': self.branch, 'path': self.path,
                    'base_sha': self.run['workspace']['base_sha'], 'local_sha': local_sha}
        snapshot = self.service.bound_run(self.caller)
        receipts = [d for d in snapshot['decisions'] if d.get('call_id') == response['call_id']]
        self.assertEqual([d['kind'] for d in receipts], ['task_tool_started', 'task_tool_finished'])
        self.assertEqual(receipts[-1]['status'], 'error')
        self.assertNotIn('experiment_result', receipts[-1])
        self.assertEqual(receipts[-1].get('experiment_failure'), expected)
        self.assertEqual(response.get('experiment_failure'), expected)
        self.assertEqual(snapshot['task_states'], {'A': 'R', 'B': 'C'})
        with self.assertRaises(ControlDenied):
            self.tool('B', READ)

    def remote_ref(self):
        return _git(self.repo, 'ls-remote', '--refs', str(self.remote), f'refs/heads/{self.branch}')

    def test_sha1_publish_under_sha256_default(self):
        self.check('A', 'claim')
        with self.sha256_default():
            a = self.tool('A', PUBLISH)
            self.assertNotEqual(self.remote_ref(), '')  # The push really happened.
            self.assertNotIn('error', a)
            self.assertTrue(self.check('A', 'success', a)['accepted'])

    def test_sha1_read_under_sha256_default(self):
        self.check('A', 'claim')
        a = self.tool('A', PUBLISH)
        self.assertTrue(self.check('A', 'success', a)['accepted'])
        self.check('B', 'claim')
        with self.sha256_default():
            b = self.tool('B', READ)
            self.assertNotIn('error', b)
            self.assertEqual(b['head_sha'], a['head_sha'])
            self.assertEqual(b['content'], self.content + '\n')
            self.assertTrue(self.check('B', 'success', b)['accepted'])

    def test_sha256_publish_and_independent_read(self):
        self.set_up_fixture('sha256')
        self.exercise_publish_and_read()

    def test_baseline_mismatch_records_no_remote_write(self):
        self.check('A', 'claim')
        _git(self.repo, 'commit', '--allow-empty', '-qm', 'advance remote HEAD')
        _git(self.repo, 'push', 'origin', 'HEAD:refs/heads/main')
        failed = self.tool('A', PUBLISH)
        self.assertEqual(self.remote_ref(), '')
        self.assert_publish_failure(failed, 'preflight', 'not_attempted')

    def test_verification_failure_after_real_push_records_completed_write(self):
        self.check('A', 'claim')
        with patch('evolis.git_experiment._read', side_effect=WorkspaceError('private verification detail')):
            failed = self.tool('A', PUBLISH)
        local = _git(self.worktree, 'rev-parse', 'HEAD')
        self.assertEqual(self.remote_ref(), f'{local}\trefs/heads/{self.branch}')
        self.assert_publish_failure(failed, 'verify', 'confirmed', local_sha=local)
        self.assertNotIn('private verification detail', str(failed))
        bogus = {'branch': self.branch, 'head_sha': local, 'worktree': str(self.worktree),
                 'url': f'https://github.com/HuAzurestar/test-repo/blob/{local}/{self.path}'}
        self.assertFalse(self.check('A', 'success', bogus)['accepted'])
        self.assertIn('error', self.tool('A', PUBLISH))
        self.assertEqual(self.remote_ref(), f'{local}\trefs/heads/{self.branch}')

    def test_push_can_fail_after_remote_accepts_write(self):
        self.check('A', 'claim')

        def lose_push_reply(cwd, *args):
            result = _git(cwd, *args)
            if args[0] == 'push':
                raise WorkspaceError('private transport detail')
            return result

        with patch('evolis.git_experiment._git', side_effect=lose_push_reply):
            failed = self.tool('A', PUBLISH)
        local = _git(self.worktree, 'rev-parse', 'HEAD')
        self.assertEqual(self.remote_ref(), f'{local}\trefs/heads/{self.branch}')
        self.assert_publish_failure(failed, 'push', 'unknown', local_sha=local)
        self.assertNotIn('private transport detail', str(failed))

    def test_already_present_identical_sha_is_not_a_successful_push(self):
        self.check('A', 'claim')

        def concurrent_writer(cwd, *args):
            if args[0] == 'push':
                _git(cwd, 'push', str(self.remote), args[-1])
            return _git(cwd, *args)

        with patch('evolis.git_experiment._git', side_effect=concurrent_writer):
            failed = self.tool('A', PUBLISH)
        local = _git(self.worktree, 'rev-parse', 'HEAD')
        self.assertEqual(self.remote_ref(), f'{local}\trefs/heads/{self.branch}')
        self.assertIn('error', failed)
        self.assert_publish_failure(failed, 'push', 'unknown', local_sha=local)

    def test_publish_and_independent_read(self):
        self.exercise_publish_and_read()

    def exercise_publish_and_read(self):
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
            failed = self.tool('A', PUBLISH)
        self.assertIn('push failed', failed['error'])
        self.assertEqual(self.remote_ref(), '')
        self.assert_publish_failure(failed, 'push', 'unknown', local_sha=_git(self.worktree, 'rev-parse', 'HEAD'))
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
