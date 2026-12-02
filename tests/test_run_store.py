import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from evolis.cli import main
from evolis import run_store
from evolis.run_store import RunConflictError, RunStore
from evolis.trajectory import TrajectoryStore
from evolis.workflow import CapabilityRegistry, WorkflowLoadError


WORKFLOW = '''schema: evolis.workflow/v1
id: example
tasks:
  - {id: B, uses: check, rely: [A], hint: 检查已提交的结果}
  - {id: A, uses: check, rely: []}
'''
CARD = '''title: 核验
guide: 使用原始规则。
tools: [{ref: example.read}]
acceptance: [{method: example.accept}]
'''
DECISION = {'task': 'A', 'action': 'success', 'evidence': ['fixture']}


def must_not_run(*args):
    raise AssertionError('storage must not invoke provider code')


class RunStoreTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.profile = Path(directory.name)
        self.workflow = self.profile / 'workflow' / 'example.yaml'
        self.card = self.profile / 'task' / 'check.yaml'
        for path, text in ((self.workflow, WORKFLOW), (self.card, CARD)):
            path.parent.mkdir()
            path.write_text(text, encoding='utf-8')
        self.store = RunStore(self.profile)
        self.acceptance = {'example.accept': must_not_run}
        self.registry = CapabilityRegistry({'example.read': must_not_run}, self.acceptance)

    def create(self):
        return self.store.create('example', self.registry)['run_id']

    def claim(self, run_id):
        return self.store.commit(run_id, expected_revision=0, task_states={'A': 'R'},
                                 decision={'task': 'A', 'action': 'claim'})

    def succeed(self, run_id):
        return self.store.commit(run_id, expected_revision=1, task_states={'A': 'S', 'B': 'P'},
                                 decision=DECISION)

    def test_initial_states_and_definition_survive_template_changes(self):
        run_id = self.create()
        before = self.store.read(run_id)
        self.assertEqual(before['task_states'], {'A': 'P', 'B': 'C'})
        self.assertEqual(before['revision'], 0)
        self.assertEqual(before['decisions'], [])
        a, b = before['definition']['tasks']
        self.assertEqual((a['id'], b['id'], b['rely']), ('A', 'B', ['A']))
        self.assertEqual(b['hint'], '检查已提交的结果')
        self.assertEqual(b['task']['guide'], '使用原始规则。')
        self.assertEqual(b['task']['acceptance'], ['example.accept'])
        self.assertEqual(b['task']['tools'], ['example.read'])

        self.card.write_text(CARD.replace('原始', '新版').replace('example.accept', 'example.other'),
                             encoding='utf-8')
        self.workflow.write_text(WORKFLOW.replace('检查已提交的结果', '新版节点指引'), encoding='utf-8')
        self.acceptance['example.other'] = must_not_run
        other = self.create()
        self.assertNotEqual(other, run_id)
        new_def = self.store.read(other)['definition']['tasks'][1]
        self.assertEqual(new_def['task']['acceptance'], ['example.other'])
        self.assertEqual(new_def['hint'], '新版节点指引')
        self.card.unlink()
        self.workflow.unlink()
        self.assertEqual(RunStore(self.profile).read(run_id), before)
        self.claim(run_id)
        self.assertEqual(self.succeed(run_id)['definition'], before['definition'])
        self.assertEqual(self.store.read(other)['task_states'], {'A': 'P', 'B': 'C'})

    def test_invalid_template_cannot_create_a_run(self):
        self.acceptance.clear()
        with self.assertRaises(WorkflowLoadError):
            self.create()
        self.assertFalse((self.profile / 'evolis').exists())

    def test_business_track_projects_only_committed_revisions_and_redacts(self):
        run_id = self.create()
        self.store.commit(run_id, expected_revision=0, task_states={'A': 'R'}, decision={
            'kind': 'checkout', 'task_name': 'A', 'action': 'claim', 'from': 'P', 'to': 'R'})
        decision = {'kind': 'checkout', 'task_name': 'A', 'action': 'success', 'from': 'R', 'to': 'E',
                    'metadata': {'password': 'never-write-this', 'reason': '原始失败原因'}}
        with self.assertRaises(RunConflictError):
            self.store.commit(run_id, expected_revision=0, task_states={'A': 'F'}, decision=decision)
        self.store.commit(run_id, expected_revision=1, task_states={'A': 'E'}, decision=decision)
        log = TrajectoryStore(self.profile)
        events = list(log.events(run_id=run_id, track='evolis'))
        self.assertEqual([event['kind'] for event in events], ['run.created', 'task.checkout', 'task.checkout'])
        self.assertEqual([event.get('outcome') for event in events], [None, None, 'error'])
        self.assertRegex(events[-1]['workflow'], r'^example@sha256:[a-f0-9]{64}$')
        self.assertEqual(events[-1]['task'], events[1]['task'])
        self.assertEqual(log.resolve_payload(events[-1])['decision']['metadata'], {
            'password': '[REDACTED]', 'reason': '原始失败原因'})
        self.assertNotIn(b'never-write-this', log.log.read_bytes())

    def test_cancel_is_terminal_and_preserves_task_and_audit_history(self):
        from evolis.checkout import Checkout
        from evolis.continuation import _candidate
        from evolis.external_await import ExternalAwait
        from evolis.query import Queries
        from evolis.session_binding import Caller, ControlDenied, SessionBinding, terminal_state

        caller = Caller('session', 'route')
        for state in ('P', 'R', 'B', 'Q'):
            with self.subTest(state=state):
                # Give the fixture valid ownership and preserve a prior control decision.
                binding = {'session_id': caller.session_id, 'session_key': caller.session_key, 'binding_id': 'binding'}
                control = {'binding': binding, 'claims': {'A': {'binding_id': 'binding', 'claim_id': 'claim'}},
                           'execution_allowed': True, 'await': {'operation_id': 'operation'}}
                run_id = self.store.create('example', self.registry, control=control)['run_id']
                decision = {'kind': 'checkout', 'task_name': 'A', 'action': 'attempt', 'from': 'R', 'to': 'B',
                            'status': 'blocked', 'metadata': {'reason': 'test'}, 'missing': [],
                            'claim_id': 'claim', 'binding_id': 'binding'}
                if state == 'B':
                    with patch('evolis.interaction.validate_block_transition'):
                        before = self.store.commit(run_id, expected_revision=0, task_states={'A': state}, decision=decision)
                else:
                    before = self.store.commit(run_id, expected_revision=0, task_states={'A': state}, decision={'kind': 'test'})
                with self.assertRaises(RunConflictError):
                    self.store.cancel(run_id, expected_revision=0)
                result = self.store.cancel(run_id, expected_revision=1, reason='retired test')
                after = self.store.read(run_id)
                self.assertTrue(result['changed'])
                self.assertEqual(after['task_states'], before['task_states'])
                self.assertEqual(after['decisions'][:-1], before['decisions'])
                self.assertEqual(after['decisions'][-1]['kind'], 'run_cancel')
                self.assertEqual(after['control']['stop_revision'], 2)
                self.assertIsNone(after['control']['binding'])
                self.assertEqual(after['control']['claims'], {})
                self.assertFalse(after['control']['execution_allowed'])
                self.assertEqual(terminal_state(after), 'cancelled')
                self.assertEqual(Queries(self.profile).run_show(run_id)['control_state'], 'cancelled')
                self.assertIn('run_cancel', [event['kind'] for event in Queries(self.profile).events(run_id)['events']])
                self.assertEqual(list(TrajectoryStore(self.profile).events(run_id=run_id, track='evolis'))[-1]['kind'],
                                 'run.run_cancel')
                self.assertFalse(self.store.cancel(run_id, expected_revision=1)['changed'])
                self.assertEqual(self.store.read(run_id), after)
                self.assertEqual(_candidate(after, caller), (None, None))
                with self.assertRaisesRegex(ValueError, 'cancelled'):
                    self.store.commit(run_id, expected_revision=2, task_states={}, control=control,
                                      decision={'kind': 'route_refresh'})
                self.assertEqual(self.store.read(run_id), after)
                service = SessionBinding(self.profile)
                with self.assertRaises(ControlDenied):
                    service.takeover(run_id, 'replacement', expected_revision=2)
                with self.assertRaises(ControlDenied):
                    Checkout(service, {}).submit(caller, 'A', 'claim')
                with self.assertRaises(ValueError):
                    self.store.set_execution(run_id, allowed=True)
                with self.assertRaises(ValueError):
                    self.store.unblock(run_id, 'A', expected_revision=2)
                with self.assertRaises(ValueError):
                    self.store.abort_wait(run_id, 'A', 'operation', expected_revision=2, reason='test')
                supervisor = ExternalAwait(service, must_not_run, lambda: True)
                with patch.object(supervisor, '_reconcile', side_effect=must_not_run), \
                     patch.object(supervisor, '_wake', side_effect=must_not_run):
                    supervisor.sweep()

    def test_cancel_allows_unbound_paused_and_ended_but_not_finished(self):
        control_cases = ({'execution_allowed': False},
                         {'execution_allowed': False, 'binding': {'session_id': 's', 'binding_id': 'b'}},
                         {'execution_allowed': True, 'session_ended': {'observed_at': 'fixture'}})
        for control in control_cases:
            run_id = self.store.create('example', self.registry, control=control)['run_id']
            self.assertTrue(self.store.cancel(run_id, expected_revision=0)['changed'])
        for states in ({'A': 'F'}, {'A': 'S', 'B': 'S'}):
            run_id = self.create()
            snapshot = self.store.commit(run_id, expected_revision=0, task_states=states, decision={'kind': 'test'})
            with self.assertRaises(ValueError):
                self.store.cancel(run_id, expected_revision=1)
            self.assertEqual(self.store.read(run_id), snapshot)

    def test_partial_state_update_and_stale_revision_are_rejected(self):
        run_id = self.create()
        old = self.claim(run_id)
        with self.assertRaisesRegex(ValueError, 'dependencies'):
            self.store.commit(run_id, expected_revision=1, task_states={'A': 'S'}, decision=DECISION)
        with self.assertRaises(RunConflictError):
            self.store.commit(run_id, expected_revision=0, task_states={}, decision=DECISION)
        self.assertEqual(RunStore(self.profile).read(run_id), old)

    def test_failed_write_never_shows_partial_json_or_advances_state(self):
        run_id = self.create()
        old = self.claim(run_id)
        real_temp = tempfile.NamedTemporaryFile

        @contextlib.contextmanager
        def interrupted_temp(*args, **kwargs):
            with real_temp(*args, **kwargs) as file:
                def partial_write(data):
                    file.write(data[:len(data) // 2])
                    file.flush()
                    self.assertEqual(RunStore(self.profile).read(run_id), old)
                    raise OSError('injected partial write')

                class InterruptedFile:
                    name = file.name
                    write = staticmethod(partial_write)

                yield InterruptedFile()

        with patch.object(run_store.tempfile, 'NamedTemporaryFile', interrupted_temp):
            with self.assertRaisesRegex(OSError, 'injected partial write'):
                self.succeed(run_id)
        self.assertEqual(RunStore(self.profile).read(run_id), old)
        self.assertFalse(list((self.profile / 'evolis').rglob('.run-*.tmp')))

        replace = run_store._replace

        def check_publication(source, target):
            self.assertEqual(RunStore(self.profile).read(run_id), old)
            replace(source, target)
            after = RunStore(self.profile).read(run_id)
            self.assertEqual(after['task_states'], {'A': 'S', 'B': 'P'})
            self.assertEqual(after['decisions'], old['decisions'] + [DECISION])

        with patch.object(run_store, '_replace', check_publication):
            new = self.succeed(run_id)
        self.assertEqual(RunStore(self.profile).read(run_id), new)
        self.assertEqual(new['revision'], 2)

    def test_process_exit_before_publication_releases_lock_and_ignores_staging(self):
        run_id = self.create()
        old = self.claim(run_id)
        code = '''
import os, sys
from evolis import run_store

def crash(*args):
    os._exit(73)

run_store._replace = crash
run_store.RunStore(sys.argv[1]).commit(sys.argv[2], expected_revision=1,
    task_states={'A': 'S', 'B': 'P'}, decision={'action': 'success'})
'''
        result = subprocess.run([sys.executable, '-c', code, str(self.profile), run_id], timeout=20)
        self.assertEqual(result.returncode, 73)
        self.assertEqual(len(list((self.profile / 'evolis').rglob('.run-*.tmp'))), 1)
        self.assertEqual(RunStore(self.profile).read(run_id), old)
        self.assertEqual(self.succeed(run_id)['task_states'], {'A': 'S', 'B': 'P'})

    def test_concurrent_processes_cannot_commit_same_revision(self):
        run_id = self.create()
        code = '''
import sys, time
from pathlib import Path
from evolis import run_store

profile, ident, worker = sys.argv[1:]
(root := Path(profile)).joinpath(worker).touch()
deadline = time.monotonic() + 10
while not (root / ('second' if worker == 'first' else 'first')).exists():
    if time.monotonic() >= deadline:
        sys.exit(75)
    time.sleep(.01)

replace = run_store._replace

def slow_replace(*args):
    time.sleep(.25)
    replace(*args)

run_store._replace = slow_replace
try:
    run_store.RunStore(profile).commit(ident, expected_revision=0,
        task_states={'A': 'R'}, decision={'worker': worker})
except run_store.RunConflictError:
    sys.exit(74)
'''
        args = [sys.executable, '-c', code, str(self.profile), run_id]
        with subprocess.Popen([*args, 'first']) as first, subprocess.Popen([*args, 'second']) as second:
            try:
                codes = {name: proc.wait(timeout=20) for name, proc in (('first', first), ('second', second))}
            finally:
                for process in (first, second):
                    if process.poll() is None:
                        process.kill()
        self.assertCountEqual(codes.values(), [0, 74])
        winner = next(name for name, code in codes.items() if code == 0)
        current = self.store.read(run_id)
        self.assertEqual(current['revision'], 1)
        self.assertEqual(current['decisions'], [{'worker': winner}])
        self.assertEqual(current['task_states'], {'A': 'R', 'B': 'C'})

    def test_cli_is_read_only_and_missing_or_invalid_ids_fail(self):
        run_id = self.create()
        files = {p: p.read_bytes() for p in self.profile.rglob('*') if p.is_file()}
        args = ['run', 'show', '--profile-root', str(self.profile)]
        output = io.StringIO()
        with contextlib.redirect_stdout(output), patch('dotenv.dotenv_values') as dotenv:
            self.assertEqual(main([*args, run_id]), 0)
            dotenv.assert_not_called()
        self.assertEqual(json.loads(output.getvalue()), self.store.read(run_id))
        for bad_id in ('0' * 32, '../outside'):
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main([*args, bad_id]), 1)
        self.assertEqual({p: p.read_bytes() for p in self.profile.rglob('*') if p.is_file()}, files)
