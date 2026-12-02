"""Cancellation CLI and recycling against disposable Profiles and real Git repos."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Barrier
from typing import Any
import unittest
from unittest.mock import patch

import evolis.cli as cli
import evolis.run_cancel as run_cancel
from evolis.run_store import RunStore
from evolis.workflow import CapabilityRegistry
from evolis.workspace import WorkspaceError


class CancellationCLITests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.profile = self.root / 'test profile'
        for name in ('workflow', 'task', 'evolis'):
            (self.profile / name).mkdir(parents=True)
        self.repo = self.root / 'source repository'
        self.repo.mkdir()
        self.git(self.repo, 'init', '-q')
        (self.repo / '.gitignore').write_text('ignored*\n', encoding='utf-8')
        (self.repo / 'tracked').write_text('base\n', encoding='utf-8')
        self.git(self.repo, 'add', '.')
        self.git(self.repo, 'commit', '-qm', 'fixture')
        self.git(self.repo, 'remote', 'add', 'origin', 'https://github.com/Test/Fixture.git')
        self.workspace_root = self.root / 'worktrees'
        self.store = RunStore(self.profile)
        (self.profile / 'task/job.yaml').write_text(
            'title: Fixture\nguide: Work\ntools: []\nacceptance: []\n', encoding='utf-8')
        self.configure()

    def git(self, cwd, *args):
        return subprocess.check_output(
            ['git', '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.org', *args],
            cwd=cwd, encoding='utf-8', stderr=subprocess.PIPE).strip()

    def configure(self, *, root=None, registry=False):
        root = root or self.workspace_root
        if registry:
            (self.profile / 'evolis/repositories.json').write_text(json.dumps({'repositories': [
                {'repository': 'Test/Fixture', 'repo_dir': str(self.repo), 'workspace_root': str(root)},
            ]}), encoding='utf-8')
        else:
            (self.profile / '.env').write_text(f'TEST_REPO_DIR="{self.repo}"\nWORKSPACE_ROOT="{root}"\n',
                                               encoding='utf-8')

    def create(self, *, git=True, nested=False):
        name = 'multica-github-development' if nested else 'fixture'
        (self.profile / f'workflow/{name}.yaml').write_text(
            f'schema: evolis.workflow/v1\nid: {name}\n' + ('workspace: git\n' if git else '') +
            'tasks:\n  - {id: job, uses: job, rely: []}\n', encoding='utf-8')
        return self.store.create(name, CapabilityRegistry({}, {}))

    def invoke(self, run, *args, action='cancel', code=0) -> Any:
        output, error = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            actual = cli.main(['run', action, run['run_id'], '--profile-root', str(self.profile), '--json', *args])
        self.assertEqual(actual, code, error.getvalue())
        return json.loads(output.getvalue()) if code == 0 else error.getvalue()

    def test_cancel_without_pruning_keeps_workspace_and_history(self):
        run = self.create()
        result = self.invoke(run, '--reason', 'Retired fixture')
        self.assertEqual(result['control_state'], 'cancelled')
        self.assertFalse(result['execution_allowed'])
        self.assertTrue(result['changed'])
        self.assertEqual(result['worktree']['status'], 'not_requested')
        self.assertTrue(Path(run['workspace']['worktree']).is_dir())
        snapshot = self.store.read(run['run_id'])
        self.assertEqual(snapshot['task_states'], run['task_states'])
        self.assertEqual(snapshot['workspace'], run['workspace'])
        self.assertEqual(snapshot['decisions'][-1]['reason'], 'Retired fixture')
        self.assertFalse(self.invoke(run)['changed'])
        self.assertEqual(self.store.read(run['run_id']), snapshot)
        self.assertIn('cancelled', self.invoke(run, action='resume', code=1))

    def test_revision_fenced_noop_never_prunes(self):
        run = self.create()
        self.invoke(run)
        with patch.object(run_cancel, '_worktree_status') as prune:
            result = run_cancel.cancel_run(self.profile, run['run_id'], expected_revision=0,
                                           source='dashboard_operator_proxy', prune_worktree=True)
        self.assertFalse(result['changed'])
        prune.assert_not_called()
        self.assertTrue(Path(run['workspace']['worktree']).is_dir())

    def test_clean_prune_removes_only_the_worktree_and_can_be_retried(self):
        run, sibling = self.create(), self.create()
        path = Path(run['workspace']['worktree'])
        branch = 'fixture-retained'
        self.git(path, 'checkout', '-qb', branch)
        self.git(path, 'commit', '--allow-empty', '-qm', 'preserve branch')
        head = self.git(path, 'rev-parse', 'HEAD')
        result = self.invoke(run, '--prune-worktree')
        self.assertEqual(result['worktree'], {'status': 'removed', 'path': str(path)})
        self.assertFalse(path.exists())
        registrations = self.git(self.repo, 'worktree', 'list', '--porcelain')
        self.assertNotIn(path.as_posix(), registrations)
        self.assertIn(Path(sibling['workspace']['worktree']).as_posix(), registrations)
        self.assertEqual(self.git(self.repo, 'rev-parse', f'refs/heads/{branch}'), head)
        self.assertEqual(self.invoke(run, '--prune-worktree')['worktree']['status'], 'already_absent')

    def test_registered_nested_detached_layout_and_neighbor_files(self):
        self.configure(registry=True)
        run = self.create(nested=True)
        container = Path(run['workspace']['run_container'])
        neighbor = container / 'operator-note'
        neighbor.write_text('keep', encoding='utf-8')
        self.assertEqual(self.invoke(run, '--prune-worktree')['worktree']['status'], 'removed')
        self.assertFalse(Path(run['workspace']['worktree']).exists())
        self.assertEqual(neighbor.read_text(encoding='utf-8'), 'keep')

    def test_dirty_workspace_is_always_preserved(self):
        for kind in ('modified', 'staged', 'untracked', 'ignored', 'assume_unchanged'):
            with self.subTest(kind=kind):
                run = self.create()
                path = Path(run['workspace']['worktree'])
                target = path / ({'untracked': 'new', 'ignored': 'ignored-note'}.get(kind, 'tracked'))
                if kind == 'assume_unchanged':
                    self.git(path, 'update-index', '--assume-unchanged', 'tracked')
                target.write_text('keep', encoding='utf-8')
                if kind == 'staged':
                    self.git(path, 'add', 'tracked')
                result = self.invoke(run, '--prune-worktree')
                self.assertEqual(result['control_state'], 'cancelled')
                self.assertEqual(result['worktree'], {'status': 'skipped_dirty', 'path': str(path)})
                self.assertEqual(target.read_text(encoding='utf-8'), 'keep')

    def test_detached_unique_commits_and_git_lock_are_preserved(self):
        run = self.create()
        path = Path(run['workspace']['worktree'])
        self.git(path, 'commit', '--allow-empty', '-qm', 'unreferenced fixture')
        result = self.invoke(run, '--prune-worktree')
        self.assertEqual(result['worktree']['status'], 'skipped_unreferenced_head')
        self.git(path, 'branch', 'retained')
        self.git(self.repo, 'worktree', 'lock', str(path))
        self.assertEqual(self.invoke(run, '--prune-worktree')['worktree']['status'], 'skipped_busy')
        self.git(self.repo, 'worktree', 'unlock', str(path))
        self.assertEqual(self.invoke(run, '--prune-worktree')['worktree']['status'], 'removed')

    def test_profile_configuration_drift_refuses_removal(self):
        run = self.create()
        self.configure(root=self.root / 'other worktrees', registry=True)
        result = self.invoke(run, '--prune-worktree')
        self.assertEqual(result['worktree']['status'], 'skipped_unverified')
        self.assertTrue(Path(run['workspace']['worktree']).is_dir())

    def test_symlink_replacement_is_not_followed(self):
        run, other = self.create(), self.create()
        path = Path(run['workspace']['worktree'])
        target = Path(other['workspace']['worktree'])
        path.rename(path.with_name('old-path'))
        try:
            path.symlink_to(target, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest('creating symlinks requires additional permissions on this host')
        self.assertEqual(self.invoke(run, '--prune-worktree')['worktree']['status'], 'skipped_unverified')
        self.assertTrue(path.is_symlink())
        self.assertTrue((target / 'tracked').is_file())

    def test_in_flight_call_refuses_removal_until_matching_completion(self):
        run = self.create()
        start = {'kind': 'task_tool_started', 'task_name': 'job', 'claim_id': 'claim',
                 'binding_id': 'binding', 'call_id': 'call'}
        self.store.commit(run['run_id'], expected_revision=0, task_states={}, decision=start)
        result = self.invoke(run, '--prune-worktree')
        self.assertEqual(result['worktree']['status'], 'skipped_busy')
        self.assertTrue(Path(run['workspace']['worktree']).exists())
        self.store.commit(run['run_id'], expected_revision=result['revision'], task_states={},
                          decision={**start, 'kind': 'task_tool_finished', 'late_after_stop': True})
        self.assertEqual(self.invoke(run, '--prune-worktree')['worktree']['status'], 'removed')

    def test_prune_failure_does_not_roll_back_cancellation(self):
        run = self.create()
        git = run_cancel._git

        def fail_remove(cwd, *args, **kwargs):
            if args[:2] == ('worktree', 'remove'):
                self.assertNotIn('--force', args)
                self.assertFalse(self.store.read(run['run_id'])['control']['execution_allowed'])
                raise WorkspaceError('internal-inspection-details')
            return git(cwd, *args, **kwargs)

        with patch.object(run_cancel, '_git', side_effect=fail_remove):
            result = self.invoke(run, '--prune-worktree')
        self.assertEqual(result['worktree']['status'], 'failed')
        self.assertNotIn('internal-inspection-details', repr(result))
        self.assertTrue(Path(run['workspace']['worktree']).exists())
        self.assertFalse(self.invoke(run)['changed'])

    def test_concurrent_prune_requests_remove_only_once(self):
        run = self.create()
        ready = Barrier(2, timeout=5)

        def cancel(_):
            ready.wait()
            return run_cancel.cancel_run(self.profile, run['run_id'], expected_revision=run['revision'],
                                         prune_worktree=True)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(cancel, range(2)))
        self.assertCountEqual([result['changed'] for result in results], [True, False])
        self.assertCountEqual([result['worktree']['status'] for result in results], ['removed', 'not_requested'])
        self.assertFalse(Path(run['workspace']['worktree']).exists())

    def test_no_workspace_and_missing_run(self):
        run = self.create(git=False)
        self.assertEqual(self.invoke(run, '--prune-worktree')['worktree']['status'], 'not_bound')
        self.assertIn('No such file', self.invoke({'run_id': '0' * 32}, code=3))


if __name__ == '__main__':
    unittest.main()
