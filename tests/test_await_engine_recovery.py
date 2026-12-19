"""Delayed first sweeps use a real journal and Run; only GitHub and delivery are fixtures."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import test_development_landing_await_probe as landing

from evolis.core.await_engine import AwaitEngine, AwaitSpec, AwaitStore, Observation
from evolis.core.await_engine.model import START_PROBE_SECONDS
from evolis.workflows.development import landing_ci

__all__ = ['LateProbeTests', 'DevelopmentRecoveryTests']


class LateProbeTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.now = 100.0
        self.observer = Mock()
        self.identity = {'actions_run_id': '41', 'actions_attempt': '2'}

    def engine(self, kind):
        return AwaitEngine(AwaitStore.for_profile(self.root), {kind: self.observer}, clock=lambda: self.now)

    def test_delayed_import_binds_running_attempt_until_original_deadline(self):
        for kind in ('github_ci', 'release_ready_ci', 'release_fixed_cd', 'development-ready-ci'):
            with self.subTest(kind=kind):
                self.now = 100.0
                self.engine(kind).register(AwaitSpec(kind, kind, {}, 105), started_at=0)
                self.observer.observe.return_value = Observation('running', identity=self.identity)
                state = self.engine(kind).poll(kind)
                self.observer.observe.assert_called_with({}, budget=5)
                if not state.started or state.identity != self.identity or state.readback is not None:
                    self.fail(f'Expected running with original identity: {state}')
                self.now = state.due_at
                self.observer.observe.return_value = Observation(
                    'passed', identity={**self.identity, 'actions_attempt': '3'})
                terminal = self.engine(kind).poll(kind)
                self.observer.observe.assert_called_with(self.identity, budget=3)
                if terminal.readback is None:
                    self.fail('missing drift result')
                if terminal.readback.cause != 'external_identity_changed':
                    self.fail("Expected 'external_identity_changed'")

    def test_unobserved_overall_deadline_is_timeout_not_missing_trigger(self):
        engine = self.engine('github_ci')
        engine.register(AwaitSpec('late', 'github_ci', {}, 100), started_at=0)
        result = engine.poll('late').readback
        if result is None:
            self.fail('missing timeout')
        if result.cause != 'await_timeout':
            self.fail("Expected 'await_timeout'")
        self.observer.observe.assert_not_called()

    def test_green_returning_after_total_timeout_does_not_pass(self):
        engine = self.engine('release_ready_ci')
        engine.register(AwaitSpec('overrun', 'release_ready_ci', {}, 101), started_at=0)

        def slow(_target, *, budget):
            self.now += budget + 1
            return Observation('passed', 'ci_passed', identity=self.identity)

        self.observer.observe.side_effect = slow
        result = engine.poll('overrun').readback
        if result is None or result.cause != 'await_timeout':
            self.fail(f'Accepted late green: {result}')

    def test_late_provider_error_is_not_proof_of_missing_workflow(self):
        engine = self.engine('release_fixed_cd')
        engine.register(AwaitSpec('cd', 'release_fixed_cd', {}, 1800), started_at=0)
        observations = [Observation('retryable', 'github_unreachable'),
                        Observation('passed', 'cd_passed', identity=self.identity)]
        self.observer.observe.side_effect = observations
        state = engine.poll('cd')
        if state.readback is not None:
            self.fail('Unexpected state.readback')
        self.now = state.due_at
        result = engine.poll('cd').readback
        if result is None:
            self.fail('missing CD success')
        if (result.cause, result.identity) != ('cd_passed', self.identity):
            self.fail("Expected ('cd_passed', self.identity)")
        if engine.poll('cd').readback != result:
            self.fail('Terminal CD result changed')
        if self.observer.observe.call_count != len(observations):
            self.fail('Should retry once and never replay a terminal operation')


class DevelopmentRecoveryTests(unittest.TestCase):
    def setUp(self):
        case = landing.LandingProbe()
        self.addCleanup(case.doCleanups)
        case.fixture(239)
        case.ready()
        self.case = case
        self.fresh: dict = dict(id=case.after + 1, event='pull_request', head_sha=case.facts['head_sha'], run_attempt=2,
                                display_title=landing.READY_TITLE, pull_requests=[case.pull], status='completed',
                                conclusion='success')
        self.identity = {'actions_run_id': str(self.fresh['id']), 'actions_attempt': '2'}
        case.runs = [dict(self.fresh, id=case.after), dict(self.fresh, id=case.after + 2, display_title='edited')]

    def restart(self):
        case = self.case
        case.host.close()
        case.now += START_PROBE_SECONDS + 10
        case.host = case.new_host()
        case.host.sweep()
        return case.journal.read(case.key)

    def verify_reads(self, api):
        pull, actions = (call.args[0][-1] for call in api.call_args_list)
        if not pull.endswith('/pulls/239') or '/actions/workflows/release-ci.yml/runs?' not in actions:
            self.fail(f'Expected one PR and one Ready workflow read: {api.call_args_list}')

    def test_delayed_journal_import_observes_already_green_once(self):
        case = self.case
        case.runs.append(self.fresh)
        with patch.object(landing.dev_ci, 'read_gh_bytes', wraps=case.api) as api:
            state = self.restart()
            case.host.sweep()
        self.verify_reads(api)
        if state.started_at != case.op['started_at']:
            self.fail("Expected case.op['started_at']")
        if state.readback is None:
            self.fail('missing Ready result')
        if (state.readback.cause, state.readback.identity) != ('ci_passed', self.identity):
            self.fail(f'Wrong Ready check: {state.readback}')
        finish, = case.rows('external_operation_finished')
        if finish['result']['identity'] != self.identity:
            self.fail('Lost the pinned attempt at handoff')
        case.deliver.assert_called_once()
        case.verify_consumption(finish)

    def test_restart_after_empty_probe_pins_running_and_resumes(self):
        case = self.case
        case.host.sweep()
        self.fresh.update(status='in_progress', conclusion=None)
        case.runs.append(self.fresh)
        state = self.restart()
        if not state.started or state.identity != self.identity:
            self.fail(f'Wrong running attempt: {state}')
        if case.read()['task_states']['landing'] != 'Q':
            self.fail("Expected 'Q'")
        case.deliver.assert_not_called()
        self.fresh.update(status='completed', conclusion='success')
        case.now = state.due_at
        case.host.sweep()
        if case.dispatch({})['state'] != 'ready_ci_verified':
            self.fail("Expected 'ready_ci_verified'")
        if case.rows('external_operation_started') != [case.op]:
            self.fail('Rearmed the Ready operation')
        case.sent.assert_called_once()
        case.merge.assert_not_called()

    def test_late_negative_probe_rejects_wrong_event_and_stale_green(self):
        with patch.object(landing.dev_ci, 'read_gh_bytes', wraps=self.case.api) as api:
            state = self.restart()
        self.verify_reads(api)
        if state.readback is None:
            self.fail('missing Ready result')
        if state.readback.cause != 'ci_not_triggered':
            self.fail("Expected 'ci_not_triggered'")
        self.fresh.update(created_at='1970-01-01T00:01:44Z', updated_at='1970-01-01T00:02:46Z')
        self.case.runs.append(self.fresh)
        if self.case.dispatch({})['state'] != 'ready_ci_failed':
            self.fail("Expected 'ready_ci_failed'")

    def legacy_miss(self):
        case = self.case
        with patch.object(landing.dev_ci, 'DevelopmentObserver') as observer:
            observer.return_value.observe.return_value = Observation(
                'mid_failed', 'ci_not_triggered', 'No start observed before probe deadline.')
            self.restart()
        self.fresh.update(created_at='1970-01-01T00:01:44Z', updated_at='1970-01-01T00:02:46Z')
        case.runs.append(self.fresh)
        return case

    def test_legacy_miss_needs_verified_receipt_and_never_rebinds(self):
        case = self.legacy_miss()
        if 'ci_not_triggered' not in case.dispatch({'merge': True})['error']:
            self.fail("Missing 'ci_not_triggered'")
        result = case.dispatch({})
        if (result['state'], result['reconciled_identity'], result['reconciled_operation_id']) != (
                'ready_ci_verified', self.identity, case.key):
            self.fail(f'Wrong recovery receipt: {result}')
        if result['external_readback']['cause'] != 'ci_not_triggered':
            self.fail('Original external receipt was overwritten')
        self.restart()
        select = landing_ci.selector(case.read(), case.accepted, case.pull)
        if select is None:
            self.fail('missing recovered selector')
        if select(case.runs) != self.fresh:
            self.fail('Lost recovered identity across restart')
        self.fresh.update(run_attempt=3)
        if select(case.runs) is not None:
            self.fail('Replaced the reconciled attempt')
        if case.dispatch({})['state'] != 'ready_ci_not_verified':
            self.fail("Expected 'ready_ci_not_verified'")
        if len(case.rows('external_operation_finished')) != 1:
            self.fail('Repeated external completion')
        if case.rows('external_operation_started') != [case.op]:
            self.fail('Rearmed the Ready operation')
        case.deliver.assert_called_once()
        case.sent.assert_called_once()
        case.merge.assert_not_called()

    def test_legacy_miss_requires_original_window_and_exact_target(self):
        case = self.legacy_miss()
        for change in ({'created_at': None}, {'created_at': '1970-01-01T00:02:41Z'},
                       {'updated_at': '1970-01-01T00:31:40Z'}, {'conclusion': 'failure'},
                       {'pull_requests': []}, {'display_title': 'edited'}):
            with self.subTest(change=change), patch.dict(self.fresh, change):
                if case.dispatch({})['state'] != 'ready_ci_failed':
                    self.fail("Expected 'ready_ci_failed'")
        if 'ci_not_triggered' not in case.dispatch({'merge': True})['error']:
            self.fail("Missing 'ci_not_triggered'")
        case.merge.assert_not_called()

    def test_approval_changed_before_recovery_prevents_provider_read(self):
        case = self.case
        approval = dict(kind='checkout', task_name='acceptance', action='success', to='S', metadata={'call_id': 'new'})
        case.store.commit(case.rid, expected_revision=case.read()['revision'], decision=approval, task_states={})
        with patch.object(landing.dev_ci, 'read_gh_bytes', wraps=case.api) as api:
            case.host.sweep()
        api.assert_not_called()
        if case.rows('external_operation_finished') != []:
            self.fail('Published a result for a superseded approval')
        case.merge.assert_not_called()
