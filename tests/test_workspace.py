import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

from evolis.multica_intake import MulticaReadFailure
from evolis.run_store import RunConflictError, _publish
from evolis.session_binding import Caller, ControlDenied, SessionBinding
from evolis.task_tools import dispatch_task_tool
from evolis.workflow import CapabilityRegistry
from evolis.workspace import GitCommandFailure, WORKSPACE_TOOLS, WorkspaceError


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.profile = self.root / 'profile'
        for directory in ('workflow', 'task'):
            (self.profile / directory).mkdir(parents=True)
        (self.profile / 'workflow/demo.yaml').write_text(
            'schema: evolis.workflow/v1\nid: demo\nworkspace: git\ntasks:\n'
            '  - {id: a, uses: a, rely: []}\n  - {id: b, uses: b, rely: [a]}\n', encoding='utf-8')
        for name, tools in [('a', '[{ref: evolis_git_status}, {ref: terminal}]'), ('b', '[]')]:
            (self.profile / f'task/{name}.yaml').write_text(
                f'title: {name}\nguide: Test\ntools: {tools}\nacceptance: []\n', encoding='utf-8')
        self.repo = self.make_repo('source repo')
        self.configure(self.repo)
        self.service = SessionBinding(self.profile)
        self.main, self.other = Caller('main', 'route'), Caller('other', 'route')
        self.registry = CapabilityRegistry({**WORKSPACE_TOOLS, 'terminal': lambda: None}, {})

    def git(self, cwd, *args):
        return subprocess.check_output(['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.org',
                                        *args], cwd=cwd, encoding='utf-8', stderr=subprocess.PIPE).strip()

    def make_repo(self, name):
        repo = self.root / name
        repo.mkdir()
        self.git(repo, 'init', '-q')
        self.advance(repo, name)
        return repo

    def advance(self, repo, value):
        (repo / 'marker.txt').write_text(value, encoding='utf-8')
        self.git(repo, 'add', '.')
        self.git(repo, 'commit', '-qm', 'test fixture')
        return self.git(repo, 'rev-parse', 'HEAD')

    def configure(self, repo, root='work trees'):
        (self.profile / '.env').write_text(
            f'TEST_REPO_DIR="{repo.as_posix()}"\nWORKSPACE_ROOT="../{root}"\n', encoding='utf-8-sig')

    def create(self, caller=None):
        return self.service.run(caller or self.main, {'workflow_name': 'demo'}, self.registry)

    def claim(self, run_id, name='a', **other_states):
        store = self.service.store
        snapshot = store.read(run_id)
        control = snapshot['control']
        control['claims'][name] = {'claim_id': name + '-claim', 'binding_id': control['binding']['binding_id']}
        return store.commit(run_id, expected_revision=snapshot['revision'], task_states={name: 'R', **other_states},
                            decision={'kind': 'test_checkout_fixture'}, control=control)

    def dispatch(self, *, name='a', tool='evolis_git_status', args=None, caller=None, turn_id=None):
        return dispatch_task_tool(self.service, caller or self.main, name, tool, args or {}, turn_id=turn_id)

    def test_isolation_and_dotenv_drift(self):
        a, b = self.create(), self.create(self.other)
        aw, bw = Path(a['workspace']['worktree']), Path(b['workspace']['worktree'])
        base = a['workspace']['base_sha']
        self.assertNotEqual(aw, bw)
        self.assertEqual(self.git(aw, 'rev-parse', 'HEAD'), base)
        self.assertEqual(self.git(bw, 'rev-parse', 'HEAD'), base)
        self.assertEqual(self.git(aw, 'rev-parse', '--abbrev-ref', 'HEAD'), 'HEAD')
        (aw / 'marker.txt').write_text('a-only', encoding='utf-8')
        self.git(aw, 'add', 'marker.txt')
        self.assertEqual(self.git(bw, 'status', '--porcelain'), '')
        self.assertEqual(self.git(self.repo, 'status', '--porcelain'), '')
        self.assertNotEqual(self.advance(self.repo, 'new head'), base)
        new_repo = self.make_repo('alternate repo')
        self.configure(new_repo, 'new work trees')
        self.assertEqual(SessionBinding(self.profile).run(self.main, {'run_id': a['run_id']}, self.registry), a)
        self.claim(a['run_id'])
        with patch.dict(os.environ, {'GIT_DIR': str(new_repo / '.git'), 'GIT_WORK_TREE': str(new_repo)}):
            self.assertIn('M ', self.dispatch()['status'])
        new = self.create(Caller('third', 'route'))['workspace']
        self.assertEqual(new['repo_dir'], str(new_repo))
        self.assertEqual(new['base_sha'], self.git(new_repo, 'rev-parse', 'HEAD'))
        self.assertEqual(Path(new['worktree']).parent, self.root / 'new work trees')
        self.assertEqual(self.git(aw, 'rev-parse', 'HEAD'), base)

    def test_dispatch_denies_unclaimed_wrong_directory_and_old_tool(self):
        a, b = self.create(), self.create(self.other)
        run_id = a['run_id']
        with self.assertRaisesRegex(ControlDenied, 'no current claim'):
            self.dispatch()
        self.claim(run_id)
        for path in (self.repo, b['workspace']['worktree'], '.', ''):
            with self.subTest(path=path), self.assertRaises(WorkspaceError):
                self.dispatch(args={'cwd': str(path)})
        with self.assertRaisesRegex(ControlDenied, 'not authorized'):
            self.dispatch(tool='terminal')
        with self.assertRaisesRegex(ControlDenied, 'no current claim'):
            self.dispatch(caller=self.other)
        self.assertEqual(self.dispatch(args={'cwd': a['workspace']['worktree']})['status'], '')
        self.claim(run_id, 'b', a='S')
        with self.assertRaises(ControlDenied):
            self.dispatch()
        with self.assertRaisesRegex(ControlDenied, 'not authorized'):
            self.dispatch(name='b')
        snapshot = self.service.store.read(run_id)
        facts = [d for d in snapshot['decisions'] if d['kind'].startswith('task_tool_')]
        self.assertEqual([d['kind'] for d in facts], ['task_tool_started', 'task_tool_finished'])
        self.assertEqual(facts[0]['call_id'], facts[1]['call_id'])
        self.assertTrue(all('turn_id' not in d and 'error_kind' not in d for d in facts))

    def test_tool_receipts_store_safe_failure_categories(self):
        run_id = self.create()['run_id']
        self.claim(run_id)
        failures = (
            (ControlDenied('fixture-sensitive-value'), 'control_denied'),
            (GitCommandFailure('push', subprocess.TimeoutExpired(['fixture-sensitive-value'], 1)), 'timeout_or_hang'),
            (MulticaReadFailure('spawn_error', errno=2), 'env_or_network'),
            (WorkspaceError('command timed out: fixture-sensitive-value'), 'tool_exec_error'),
            (RuntimeError('fixture-sensitive-value'), 'tool_exec_error'),
        )
        for exc, kind in failures:
            with self.subTest(exception=type(exc).__name__), patch.dict(
                WORKSPACE_TOOLS, {'evolis_git_status': Mock(side_effect=exc)},
            ):
                reply = self.dispatch(turn_id='failure-turn')
                start, finish = self.service.store.read(run_id)['decisions'][-2:]
                self.assertEqual(start['call_id'], reply['call_id'])
                self.assertEqual(finish['call_id'], reply['call_id'])
                self.assertEqual([row['turn_id'] for row in (start, finish)], ['failure-turn'] * 2)
                self.assertNotIn('error_kind', start)
                self.assertEqual((finish['status'], finish['error_kind']), ('error', kind))
                self.assertNotIn('fixture-sensitive-value', str(finish))

    def test_in_flight_tool_result_is_readable_after_takeover(self):
        run_id = self.create()['run_id']
        self.claim(run_id)
        store = self.service.store

        def handler(*_):
            current = store.read(run_id)
            self.service.takeover(run_id, self.other.session_id, expected_revision=current['revision'])
            return {'status': 'fixture'}

        with patch.dict(WORKSPACE_TOOLS, {'evolis_git_status': handler}):
            outcome = self.dispatch(turn_id='original-turn')
        self.assertTrue(outcome['late_after_takeover'])
        finish = store.read(run_id)['decisions'][-1]
        self.assertEqual(finish['turn_id'], 'original-turn')
        self.assertEqual(finish['tool_name'], 'evolis_git_status')
        service = SessionBinding(self.profile)
        service.run(self.other, {'run_id': run_id}, self.registry)
        result = service.operation(self.other, outcome['call_id'])
        self.assertEqual(result['receipt'], {'status': 'ok', 'result': {'status': 'fixture'},
                                             'late_after_takeover': True})
        self.assertEqual(store.read(run_id)['task_states'], {'a': 'R', 'b': 'C'})

    def test_revision_conflict_never_executes_tool(self):
        self.claim(self.create()['run_id'])
        with patch.object(self.service.store, 'commit', side_effect=RunConflictError('stale')):
            with patch.dict(WORKSPACE_TOOLS, {'evolis_git_status': Mock()}) as tools:
                with self.assertRaises(RunConflictError):
                    self.dispatch()
                tools['evolis_git_status'].assert_not_called()

    def test_late_result_does_not_advance_successor(self):
        run_id = self.create()['run_id']
        self.claim(run_id)

        def handler(cwd, args):
            self.claim(run_id, 'b', a='S')
            return {'status': 'late'}

        with patch.dict(WORKSPACE_TOOLS, {'evolis_git_status': handler}):
            call = self.dispatch()
        snapshot = self.service.store.read(run_id)
        self.assertEqual(snapshot['task_states'], {'a': 'S', 'b': 'R'})
        self.assertEqual(snapshot['decisions'][-1]['task_name'], 'a')
        self.assertEqual(snapshot['decisions'][-1]['call_id'], call['call_id'])

    def test_missing_config_or_failed_publication_never_exposes_a_run(self):
        (self.profile / '.env').write_text('TEST_REPO_DIR=missing\n', encoding='utf-8')
        with self.assertRaisesRegex(WorkspaceError, 'same .env'):
            self.create()
        self.configure(self.repo)
        with patch('evolis.run_store._publish', side_effect=OSError('unpublished')):
            with self.assertRaises(OSError):
                self.create()
        self.assertEqual(list(self.service.store.list_runs()), [])
        self.assertEqual(list((self.profile / 'evolis/runs').iterdir()),
                         [self.profile / 'evolis/runs/binding.lock'])
        self.assertEqual(list((self.root / 'work trees').iterdir()), [])
        self.assertEqual(self.git(self.repo, 'worktree', 'list', '--porcelain').count('worktree '), 1)

    def test_repeated_invalid_workspace_does_not_accumulate_run_directories(self):
        (self.root / 'blocked').write_text('not a directory', encoding='utf-8')
        self.configure(self.repo, 'blocked')
        runs = self.profile / 'evolis/runs'
        existing = runs / ('f' * 32)
        existing.mkdir(parents=True)
        (existing / 'writer.lock').touch()
        for _ in range(3):
            with self.assertRaises(OSError):
                self.create()
        self.assertEqual(list(self.service.store.list_runs()), [])
        self.assertEqual(set(runs.iterdir()), {existing, runs / 'binding.lock'})
        self.assertTrue((existing / 'writer.lock').is_file())

    def test_unpublished_run_cannot_create_writer_lock_or_remove_existing_reservation(self):
        run_id = UUID(int=1)
        path = self.profile / 'evolis/runs' / run_id.hex
        path.mkdir(parents=True)
        with self.assertRaises(FileNotFoundError):
            self.service.store.commit(run_id.hex, expected_revision=0, task_states={}, decision={'kind': 'test'})
        with patch('evolis.run_store.uuid4', return_value=run_id), self.assertRaises(FileExistsError):
            self.create()
        self.assertTrue(path.is_dir())
        self.assertEqual(list(path.iterdir()), [])
        self.assertFalse((self.root / 'work trees').exists())

    def test_failed_publication_preserves_modified_worktree(self):
        def fail_after_edit(path, snapshot):
            worktree = Path(snapshot['workspace']['worktree'])
            (worktree / 'keep.txt').write_text('uncommitted work', encoding='utf-8')
            raise OSError('unpublished')

        with patch('evolis.run_store._publish', side_effect=fail_after_edit):
            with self.assertRaisesRegex(OSError, 'unpublished'):
                self.create()
        self.assertEqual(list(self.service.store.list_runs()), [])
        self.assertFalse(any(path.is_dir() for path in (self.profile / 'evolis/runs').glob('*')))
        kept, = (self.root / 'work trees').glob('*/keep.txt')
        self.assertEqual(kept.read_text(encoding='utf-8'), 'uncommitted work')

    def test_failure_after_publication_preserves_published_run_and_worktree(self):
        def fail_after_publish(path, snapshot):
            _publish(path, snapshot)
            raise OSError('after publication')

        with patch('evolis.run_store._publish', side_effect=fail_after_publish):
            with self.assertRaisesRegex(OSError, 'after publication'):
                self.create()
        committed, = self.service.store.list_runs()
        self.assertTrue(Path(committed['workspace']['worktree']).is_dir())
        self.claim(committed['run_id'])

    def test_launcher_dotenv_fallback_does_not_mix_sources(self):
        launcher = self.root / '.env'
        launcher.write_text('TEST_REPO_DIR="source repo"\nWORKSPACE_ROOT=launcher-worktrees\n', encoding='utf-8')
        (self.profile / '.env').unlink()
        with patch.dict(os.environ, {'EVOLIS_LAUNCHER_ENV_FILE': str(launcher)}):
            self.assertEqual(Path(self.create()['workspace']['worktree']).parent, self.root / 'launcher-worktrees')
            (self.profile / '.env').write_text('WORKSPACE_ROOT=profile-only\n', encoding='utf-8')
            with self.assertRaisesRegex(WorkspaceError, 'same .env'):
                self.create(self.other)
