import json
import tempfile
import unittest
from pathlib import Path

from evolis.connectors.github.ci_observer import KIND as GITHUB
from evolis.connectors.github.ci_observer import GitHubCIObserver, GitHubReadError
from evolis.connectors.multica.multica_integration import MulticaReadFailure
from evolis.connectors.multica.runtime_observer import KIND as MULTICA
from evolis.connectors.multica.runtime_observer import MulticaRuntimeObserver
from evolis.core.await_engine import AwaitEngine, AwaitSpec, AwaitStore, register_await_observers

HEAD = 'b' * 40
PR = {'repository': 'fixture/evolis', 'pr_number': '19', 'head_sha': HEAD}
JOB_URL = 'https://github.com/fixture/evolis/actions/runs/41/job/53'
WS = '11111111-1111-4111-8111-111111111111'
ISSUE = '22222222-2222-4222-8222-222222222222'
RUNTIME = '33333333-3333-4333-8333-333333333333'
BOUND = {'workspace_id': WS, 'issue_id': ISSUE, 'project_id': '44444444-4444-4444-8444-444444444444'}
ISSUE_ROW = {'id': ISSUE, 'workspace_id': WS, 'project_id': BOUND['project_id'], 'status': 'in_progress'}


class GitHubFixture:
    def __init__(self):
        self.draft = False
        self.calls = []
        self.checks = []
        self.runs = []
        self.jobs = []
        self.limit = False

    def read(self, argv, budget):
        self.calls.append((argv[-1], budget))
        url = argv[-1]
        if self.limit:
            raise GitHubReadError('rate_limited', exit_code='1')
        if url.endswith('/logs'):
            return b'hidden prefix\n' * 3000 + b'AssertionError: expected 42\ntoken=fixture-secret\n'
        if '/check-runs?' in url:
            return json.dumps([{'check_runs': self.checks}]).encode()
        if '/actions/runs?' in url:
            return json.dumps([{'workflow_runs': self.runs}]).encode()
        if '/attempts/2/jobs?' in url:
            return json.dumps([{'jobs': self.jobs}]).encode()
        if url.endswith('/pulls/19'):
            return json.dumps({'draft': self.draft, 'number': 19, 'head': {'sha': HEAD}}).encode()
        raise AssertionError(url)

    def running(self):
        self.runs = [dict(id=41, workflow_id=31, event='pull_request', head_sha=HEAD, status='in_progress',
                          pull_requests=[{'number': 19}], created_at='2026-12-01T00:00:00Z', name='CI')]

    def fail_job(self):
        job = dict(id=53, name='unit test', head_sha=HEAD, app={'slug': 'github-actions'}, details_url=JOB_URL)
        self.checks = [dict(job, status='completed', conclusion='failure'),
                       dict(job, id=54, name='slow job', status='in_progress', conclusion=None,
                            details_url=JOB_URL.removesuffix('53') + '54')]


class AwaitFaultTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = AwaitStore.for_profile(self.root)
        self.now = 100.0
        self.gh = GitHubFixture()
        self.registry = {GITHUB: GitHubCIObserver(self.gh.read)}
        self.engine = AwaitEngine(self.store, self.registry, clock=lambda: self.now)

    def test_draft_fails_immediately_without_check_reads(self):
        self.gh.draft = True
        got = self.engine.trigger(AwaitSpec('draft', GITHUB, PR, 3600)).readback
        assert got is not None
        self.assertEqual((got.outcome, got.cause), ('failed', 'ci_not_triggered'))
        self.assertEqual(len(self.gh.calls), 1)

    def test_untriggered_fails_at_60_seconds_not_overall_timeout(self):
        state = self.engine.trigger(AwaitSpec('unstarted', GITHUB, PR, 3600))
        while state.due_at < 160:
            self.now = state.due_at
            state = self.engine.poll('unstarted')
            self.assertIsNone(state.readback)
        self.now = 159.999
        self.assertIsNone(self.engine.poll('unstarted').readback)
        self.now = 160
        got = self.engine.poll('unstarted').readback
        assert got is not None
        self.assertEqual(got.cause, 'ci_not_triggered')
        self.assertEqual(self.store.pending_wakes()[0].readback, got)

    def test_failed_job_returns_without_waiting_for_slow_job(self):
        self.gh.running()
        state = self.engine.trigger(AwaitSpec('failure', GITHUB, PR, 3600))
        self.assertTrue(state.started)
        self.gh.fail_job()
        self.now = state.due_at
        got = self.engine.poll('failure').readback
        assert got is not None
        self.assertEqual((got.outcome, got.cause, got.logs_ref), ('failed', 'ci_mid_failed', JOB_URL))
        self.assertIn('unit test: failure', got.evidence_summary)
        self.assertIn('AssertionError: expected 42', got.evidence_summary)
        self.assertNotIn('fixture-secret', got.evidence_summary)
        self.assertNotIn('hidden prefix', got.evidence_summary.split('AssertionError:')[-1])
        self.assertLessEqual(self.gh.calls[-1][1], 3)
        self.assertTrue(self.gh.calls[-1][0].endswith('/actions/jobs/53/logs'))

    def test_previous_actions_attempt_cannot_fail_current_attempt(self):
        self.gh.running()
        self.gh.fail_job()
        self.gh.runs[0]['run_attempt'] = 2
        self.gh.jobs = [dict(self.gh.checks[0], id=55, status='in_progress', conclusion=None)]
        state = self.engine.trigger(AwaitSpec('rerun', GITHUB, PR, 3600))
        self.assertEqual(AwaitStore.for_profile(self.root).due(state.due_at), ['rerun'])
        self.assertIsNone(state.readback)
        self.assertFalse(any(url.endswith('/logs') for url, _ in self.gh.calls))

    def test_runtime_cli_error_gets_three_retries_then_circuit_opens(self):
        calls = []

        def read(argv, _env, _budget):
            if 'runtime' in argv:
                calls.append(self.now)
                raise MulticaReadFailure('cli_exit', exit_code=1)
            return ISSUE_ROW

        registry = {}
        register_await_observers(registry, {MULTICA: MulticaRuntimeObserver(['multica'], None, BOUND, run=read)})
        engine = AwaitEngine(self.store, registry, clock=lambda: self.now)
        state = engine.trigger(AwaitSpec('runtime', MULTICA, {'runtime_id': RUNTIME}, 3600))
        for when in (101, 103, 107):
            self.assertEqual(state.due_at, when)
            self.assertIsNone(engine.poll('runtime').readback)  # no early retry
            self.now = when
            state = engine.poll('runtime')
        self.assertEqual(calls, [100, 101, 103, 107])
        assert state.readback is not None
        self.assertEqual((state.phase, state.readback.cause), ('DEGRADED', 'runtime_unreachable'))
        self.assertEqual([row['exit_code'] for row in state.readback.errors], ['1'] * 4)
        self.now += 600
        self.assertEqual(engine.poll('runtime'), state)
        self.assertEqual(len(calls), 4)

    def test_runtime_heartbeat_offline_and_child_identity(self):
        child = '55555555-5555-4555-8555-555555555555'
        runtime = {'id': RUNTIME, 'workspace_id': WS, 'status': 'offline'}

        def read(argv, _env, _budget):
            if 'runtime' in argv:
                return {'runtimes': [runtime]}
            if child in argv:
                return {**ISSUE_ROW, 'id': child, 'parent_issue_id': ISSUE, 'status': 'done'}
            return ISSUE_ROW

        observer = MulticaRuntimeObserver(['multica'], None, BOUND, run=read, clock=lambda: self.now)
        target = {'runtime_id': RUNTIME, 'condition': 'child_done', 'child_id': child}
        self.assertEqual(observer.observe(target, budget=1).facts['kind'], 'runtime_not_online')
        self.now = 1000
        runtime.update(status='online', last_heartbeat_at='1970-01-01T00:00:15.000000123Z')
        self.assertEqual(observer.observe(target, budget=1).facts['kind'], 'heartbeat_lost')
        runtime.pop('last_heartbeat_at')
        self.assertEqual(observer.observe(target, budget=1).cause, 'issue_done')

    def test_readback_survives_session_disappearance_and_wake_ack(self):
        self.gh.draft = True
        spec = AwaitSpec('closed', GITHUB, PR, 3600, scope={'session_id': 'closed-session', 'claim_id': 'claim-1'})
        state = self.engine.trigger(spec)
        # No active session or observer is needed to read the result after restart.
        reopened = AwaitStore.for_profile(self.root)
        wakes = reopened.pending_wakes()
        self.assertEqual(len(wakes), 1)
        self.assertEqual((wakes[0].scope, wakes[0].readback), (spec.scope, state.readback))
        self.assertEqual(self.engine.trigger(spec), state)
        self.assertEqual(len(reopened.pending_wakes()), 1)
        self.assertTrue(reopened.acknowledge_wake('closed'))
        self.assertFalse(reopened.acknowledge_wake('closed'))
        self.assertEqual(reopened.pending_wakes(), [])
        self.assertEqual(reopened.read('closed').readback, state.readback)

    def test_rate_limit_is_distinct_and_target_is_immutable(self):
        self.gh.limit = True
        self.assertEqual(self.registry[GITHUB].observe(PR, budget=2).status, 'rate_limited')
        self.engine.trigger(AwaitSpec('same', GITHUB, PR, 3600))
        with self.assertRaises(ValueError):
            self.engine.trigger(AwaitSpec('same', GITHUB, {**PR, 'pr_number': '20'}, 3600))