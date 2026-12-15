"""Exercise the native Ready CI boundary in disposable Runs with simulated GitHub and transport."""

import json
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from evolis.adapters.hermes import development_await as dev_ci
from evolis.adapters.hermes.external_await import ExternalAwait
from evolis.connectors.github.release_observer import READY_TITLE
from evolis.core.assets.asset_install import CAPABILITIES, AssetManager
from evolis.core.await_engine import AwaitStore
from evolis.core.await_engine.model import START_PROBE_SECONDS
from evolis.core.checkout import BUILTIN_ACCEPTANCE, Checkout
from evolis.core.continuation import Continuation
from evolis.core.query import Queries
from evolis.core.run_events import read_observations
from evolis.core.session_binding import Caller, SessionBinding
from evolis.core.task_tools import dispatch_task_tool
from evolis.surfaces.dashboard.dashboard_runs import run_diagnostics
from evolis.surfaces.dashboard_api.read_delegation import queued_delegation
from evolis.workflows.development import builtin_pipeline as pipe

REPO = 'HuAzurestar/hermes-evolis'
BASE = 'aa35a7965631a288d86ffffabedd6617de9c93d9'
PINS = {
    238: ('925d17b7f3b9f05be328d033649169493bad2221', 'release-20261214113153-f90', 49282518808),
    239: ('95a409845949acbc64fd78c100d775a6ca0fa36c', 'release-20261214121209-ec3', 49288646020),
}
MODE = dict(landing_mode='direct', merge_method='squash', auto_ready_on_approve=True)
TASK = 'landing'


class LandingProbe(unittest.TestCase):
    pull: dict
    facts: dict
    accepted: dict

    def fixture(self, number):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        AssetManager(self.root).mutate('add', pipe.EVOLIS)
        self.service = SessionBinding(self.root)
        self.store = self.service.store
        self.caller = Caller('fixture', 'agent:main:telegram:dm:fixture')
        binding = dict(binding_id='owner', session_id=self.caller.session_id, session_key=self.caller.session_key)
        control = dict(binding=binding, claims={}, execution_allowed=True)
        scope = dict(repository=REPO, workflow_config={'landing': MODE})
        workspace = dict(worktree=str(self.root), repo_dir=str(self.root), base_sha=BASE)
        with patch('evolis.core.run_store.create_workspace', return_value=workspace):
            run = self.store.create(pipe.EVOLIS, CAPABILITIES, control=control, execution_scope=scope)
        self.rid = run['run_id']
        states = dict.fromkeys(run['task_states'], 'S')
        states.update(landing='P', report='C')
        self.store.commit(self.rid, expected_revision=0, decision=dict(
            kind='checkout', task_name='acceptance', action='success', to='S', metadata={'call_id': 'approval'}),
            task_states=states)
        target = patch.object(pipe, 'release_target', return_value=PINS[number][1])
        target.start()
        self.addCleanup(target.stop)
        if not Checkout(self.service, BUILTIN_ACCEPTANCE).submit(self.caller, TASK, 'claim')['accepted']:
            self.fail('Required condition missing')
        self.claim = self.read()['control']['claims'][TASK].copy()
        self.now = 100.0
        self.deliver = Mock(return_value=True)
        self.cont = Continuation(self.service, self.deliver)
        provider = patch.object(dev_ci, 'read_gh_bytes', self.api)
        provider.start()
        self.addCleanup(provider.stop)
        self.host = self.new_host()
        self.journal = AwaitStore.for_profile(self.root)
        head, branch, self.after = PINS[number]
        self.facts = dict(pr_number=number, head_sha=head, base_sha=BASE,
                          policy=dict(repository=REPO, base_branch=branch))
        self.pull = dict(number=number, draft=True, state='open', merged=False, node_id='PR_fixture',
                         head={'sha': head}, base={'sha': BASE, 'ref': branch})
        self.accepted = dict(self.facts, landing_policy=MODE)
        self.permission = True
        self.sent = Mock(side_effect=lambda *_: self.pull.update(draft=False))
        self.merge = Mock(side_effect=AssertionError('unexpected merge'))

    def read(self):
        return self.store.read(self.rid)

    def rows(self, kind):
        return [d for d in self.read()['decisions'] if d['kind'] == kind]

    def new_host(self):
        host = ExternalAwait(self.service, self.deliver, lambda: True, clock=lambda: self.now)
        self.addCleanup(host.close)
        return host

    def github(self, _cwd, path):
        if path == 'user':
            return {'login': 'HuAzurestar'}
        if '/actions/workflows/release-ci.yml/runs?' not in path:
            self.fail(path)
        if 'per_page=100' in path:
            return dict(total_count=len(self.runs), workflow_runs=self.runs)
        row = dict(id=self.after, event='pull_request', head_sha=self.facts['head_sha'], pull_requests=[self.pull])
        return dict(total_count=1, workflow_runs=[row])

    def dispatch(self, args):
        prior = {pipe.PREPARE: {}, pipe.REVIEW: self.facts, pipe.ACCEPT: self.accepted}
        with (patch('evolis.core.task_tools.bound_worktree', return_value=self.root),
              patch.object(pipe, '_ready', side_effect=lambda _, tool: prior[tool]),
              patch.object(pipe, '_spec', return_value=self.facts['policy']),
              patch.object(pipe, '_pr', side_effect=lambda *_a, **_kw: ('pr', self.pull.copy(), self.facts.copy())),
              patch.object(pipe, '_merge_permission', return_value=self.permission),
              patch.object(pipe.gh, '_gh', side_effect=self.github),
              patch.object(pipe.gh, '_ready_for_review', self.sent), patch.object(pipe.gh, '_cli', self.merge)):
            return dispatch_task_tool(self.service, self.caller, TASK, pipe.LAND, args,
                                      turn_id='origin', external=self.host)

    def ready(self):
        reply = self.dispatch({'merge': True})
        if reply.get('state') != 'github_checks_pending_or_blocked':
            self.fail("Expected 'github_checks_pending_or_blocked'")
        if reply['draft'] is not False:
            self.fail('Expected False')
        self.sent.assert_called_once()
        self.merge.assert_not_called()
        snap = self.read()
        self.op, = self.rows('external_operation_started')
        self.key = self.op['operation_id']
        if (snap['task_states'][TASK], reply.get('task_state'), reply.get('operation_id')) != ('Q', 'Q', self.key):
            self.fail(str(reply))
        if snap['control']['await']['operation_id'] != self.key or self.op['provider'] != dev_ci.PROVIDER:
            self.fail('Missing durable development wait')
        if snap['decisions'][-2]['call_id'] != reply['call_id'] or snap['decisions'][-1] != self.op:
            self.fail('Not the exact dispatch receipt and wait')
        if self.op['target']['approval_id'] != 'approval' or self.op['target']['source_id'] != reply['call_id']:
            self.fail('Wrong approval or Ready intent')
        intent, = self.rows('delivery_write_intent')
        if intent['ready_after'] != self.after:
            self.fail('Expected self.after')
        if intent['call_id'] != reply['call_id']:
            self.fail("Expected reply['call_id']")
        if intent['ready_scope']['candidate'] != self.accepted:
            self.fail('Expected self.accepted')
        return intent

    def api(self, args, _budget):
        path = args[-1]
        if path.endswith('/pulls/' + str(self.pull['number'])):
            return json.dumps(self.pull).encode()
        if '/actions/workflows/release-ci.yml/runs?' not in path:
            self.fail("Missing '/actions/workflows/release-ci.yml/runs?'")
        return json.dumps(dict(total_count=len(self.runs), workflow_runs=self.runs)).encode()

    def start_ci(self):
        self.ready()
        target = self.op['target']
        fresh = dict(id=self.after + 1, event='pull_request', head_sha=target['head_sha'], run_attempt=1,
                     display_title=READY_TITLE, pull_requests=[self.pull], status='in_progress', conclusion=None)
        old = dict(fresh, id=self.after, status='completed', conclusion='success')
        self.runs = [dict(old, id=self.after + 2, display_title='Evolis Release CI: edited'), old, fresh]
        self.host.sweep()
        self.spec = self.journal.read(self.key).spec
        return fresh

    def test_native_reconnect_and_duplicate(self):
        for number in PINS:
            with self.subTest(pr=number):
                self.fixture(number)
                fresh = self.start_ci()
                self.check_slow_wait()
                self.host.close()
                self.service.finalize_session(self.caller.session_id)
                self.host = self.new_host()
                journal = self.journal
                stale = journal.read(self.spec.await_id)
                if stale.identity != {'actions_run_id': str(fresh['id']), 'actions_attempt': '1'}:
                    self.fail("Expected {'actions_run_id': str(fresh['id']), 'actions_attempt': '1'}")
                fresh.update(status='completed', conclusion='success')
                self.now += 21
                self.host.sweep()
                terminal = journal.read(self.key)
                if terminal.readback is None:
                    self.fail('no terminal result')
                if terminal.readback.cause != 'ci_passed':
                    self.fail("Expected 'ci_passed'")
                if journal.commit(replace(stale, revision=terminal.revision)) != terminal:
                    self.fail('Expected terminal')
                if [w.await_id for w in journal.pending_wakes()] != [self.spec.await_id]:
                    self.fail('Expected [self.spec.await_id]')
                self.host.sweep()
                self.deliver.assert_not_called()
                if self.read()['task_states'][TASK] != 'Q':
                    self.fail("Expected 'Q'")
                self.verify_resume(journal)

    def check_slow_wait(self):
        for tick in range(5):
            self.now += 21
            self.runs.reverse()
            self.host.sweep()
            self.cont.finish(self.caller, f'idle-{tick}')
            if Queries(self.root).run_show(self.rid)['state'] != 'Q':
                self.fail("Expected 'Q'")
        if self.rows('stalled_alert') or self.rows('continuation_offer'):
            self.fail('Unexpected effect or duplicate')

    def verify_resume(self, journal):
        self.service.run(self.caller, {'run_id': self.rid}, CAPABILITIES)
        with patch.object(dev_ci.DevelopmentObserver, 'observe', side_effect=AssertionError('unexpected replay')):
            self.host.sweep()
            self.host.sweep()
        finish, = self.rows('external_operation_finished')
        for key in ('claim_id', 'binding_id', 'operation_id', 'target'):
            if finish[key] != self.op[key]:
                self.fail('Expected self.op[key]')
        if self.read()['task_states'][TASK] != 'R':
            self.fail("Expected 'R'")
        if journal.pending_wakes() or journal.retirement(self.key):
            self.fail('Missing durable ACK')
        self.now += 600
        self.host.sweep()
        self.deliver.assert_called_once()
        self.verify_consumption(finish)

    def verify_consumption(self, finish):
        token = self.deliver.call_args.args[0]
        stale_token = token.replace(finish['delivery_id'], '0' * 32)
        self.cont.consume(self.caller, 'stale', stale_token)
        wake = self.cont.consume(self.caller, 'valid', token)
        if wake is None:
            self.fail('no continuation')
        if 'evolis_land_promote' in wake['context'] or 'Development Ready CI returned' not in wake['context']:
            self.fail('Wrong guidance')
        self.cont.consume(self.caller, 'duplicate', token)
        self.host.sweep()
        self.deliver.assert_called_once()
        consumed = [e['turn_id'] for e in read_observations(self.store, self.read())
                    if e['kind'] == 'delivery_consumed']
        if consumed != ['valid']:
            self.fail("Expected ['valid']")
        if self.rows('interaction_wait') or self.rows('stalled_alert'):
            self.fail('Unexpected effect or duplicate')
        if self.dispatch({}).get('state') != 'ready_ci_verified':
            self.fail('Missing read-only revalidation')
        self.permission = False
        if 'not permitted' not in self.dispatch({'merge': True}).get('error', ''):
            self.fail("Missing 'not permitted'")
        if len(self.rows('delivery_write_intent')) != 1:
            self.fail('Expected 1')
        self.sent.assert_called_once()
        self.merge.assert_not_called()

    def test_pinned_attempt_and_drift_fail_closed(self):
        for cause in ('check_attempt_changed', 'pr_head_changed', 'pr_base_changed', 'ci_failed'):
            with self.subTest(cause=cause):
                self.fixture(238)
                fresh = self.start_ci()
                fresh.update(status='completed', conclusion='success')
                if cause == 'check_attempt_changed':
                    fresh['run_attempt'] = 2
                elif cause == 'ci_failed':
                    fresh['conclusion'] = 'failure'
                else:
                    self.pull[cause.split('_')[1]]['sha'] = 'e' * 40
                self.now += 21
                self.host.sweep()
                state = self.journal.read(self.key)
                if state.readback is None:
                    self.fail('missing terminal failure')
                if (state.readback.outcome, state.readback.cause) != ('failed', cause):
                    self.fail("Expected ('failed', cause)")
                if len(self.rows('delivery_write_intent')) != 1:
                    self.fail('Expected 1')
                self.merge.assert_not_called()

    def test_changed_approval_scope_no_ready_or_merge(self):
        for field in ('base_sha', 'head_sha', 'landing_policy'):
            with self.subTest(field=field):
                self.fixture(239)
                self.accepted[field] = dict(MODE, landing_mode='manual') if field == 'landing_policy' else 'f' * 40
                if 'different candidate or landing policy' not in self.dispatch({'merge': True}).get('error', ''):
                    self.fail("Missing 'different candidate or landing policy'")
                self.sent.assert_not_called()
                self.merge.assert_not_called()
                if self.rows('delivery_write_intent'):
                    self.fail('Unexpected effect or duplicate')

    def test_stop_fences_late_success(self):
        self.fixture(239)
        fresh = self.start_ci()
        fresh.update(status='completed', conclusion='success')
        self.now += 21

        def stop(args, budget):
            response = self.api(args, budget)
            if '/actions/' in args[-1]:
                self.store.set_execution(self.rid, allowed=False, expected_revision=self.read()['revision'])
            return response

        with patch.object(dev_ci, 'read_gh_bytes', stop):
            self.host.sweep()
        self.host.sweep()
        retired = self.journal.retirement(self.key)
        if not retired or retired[0] != 'stopped':
            self.fail('Late result was not retired')
        if self.read()['control']['execution_allowed']:
            self.fail('Unexpected effect or duplicate')
        if self.rows('external_operation_finished'):
            self.fail('Unexpected effect or duplicate')
        self.deliver.assert_not_called()
        self.store.set_execution(self.rid, allowed=True, expected_revision=self.read()['revision'])
        self.host.sweep()
        stopped, = self.rows('external_operation_finished')
        if stopped['result']['cause'] != 'stopped' or 'approval changed' not in self.dispatch({'merge': True})['error']:
            self.fail('Resume reused an old authorization')
        self.merge.assert_not_called()

    def test_development_ready_ci_wait_labels(self):
        for number in PINS:
            with self.subTest(pr=number):
                self.fixture(number)
                self.ready()
                snapshot = self.read()
                run = Queries(self.root).run_show(self.rid)
                card = queued_delegation(None, snapshot, SimpleNamespace(**run))
                diagnostics = run_diagnostics(run, '', {})
                if not card or card.target != 'Development Ready CI' or '等待开发 PR 的 Ready CI' not in diagnostics:
                    self.fail('Missing development Ready CI label in queued delegation or Run diagnostics')
                if self.read() != snapshot or run['state'] != 'Q':
                    self.fail('Reading wait labels changed the queued Run')
                self.sent.assert_called_once()
                self.merge.assert_not_called()

    def test_missing_ready_ci_is_not_triggered(self):
        self.fixture(239)
        self.ready()
        self.runs = []
        self.host.sweep()
        self.now += START_PROBE_SECONDS + 1
        self.host.sweep()
        finish, = self.rows('external_operation_finished')
        result = finish['result']
        if (finish['operation_id'], result['outcome'], result['cause']) != (self.key, 'failed', 'ci_not_triggered'):
            self.fail(f'Wrong start probe outcome: {result}')
        if self.dispatch({}).get('state') != 'ready_ci_failed' or self.journal.pending_wakes():
            self.fail('Untriggered CI was not terminal')
        self.sent.assert_called_once()
        self.merge.assert_not_called()

    def test_timeout_does_not_rearm_or_accept_late_success(self):
        self.fixture(238)
        fresh = self.start_ci()
        self.now += self.spec.timeout
        self.host.sweep()
        end = self.journal.read(self.key)
        if end.readback is None:
            self.fail('missing terminal timeout')
        if end.readback.cause != 'await_timeout':
            self.fail("Expected 'await_timeout'")
        fresh.update(status='completed', conclusion='success')
        self.host.sweep()
        if self.dispatch({}).get('state') != 'ready_ci_failed':
            self.fail('Terminal timeout was not preserved')
        if 'await_timeout' not in self.dispatch({'merge': True}).get('error', ''):
            self.fail('Late success authorized a write')
        if len(self.rows('external_operation_started')) != 1 or self.journal.pending_wakes():
            self.fail('Rearmed a timed out operation')
        self.sent.assert_called_once()
        self.merge.assert_not_called()

    def succeed(self):
        self.fixture(238)
        fresh = self.start_ci()
        fresh.update(status='completed', conclusion='success')
        self.now += 21
        self.host.sweep()
        self.pull.update(mergeable=True, mergeable_state='clean')
        return fresh

    def test_finish_before_ack_recovered_without_replaying(self):
        with patch.object(AwaitStore, 'acknowledge_wake', return_value=False):
            self.succeed()
        if not self.journal.pending_wakes():
            self.fail('Lost crash-window fixture')
        self.host.close()
        self.host = self.new_host()
        self.now += 600
        self.host.sweep()
        self.deliver.assert_called_once()
        if self.journal.pending_wakes() or len(self.rows('external_operation_finished')) != 1:
            self.fail('Outbox handoff was lost or duplicated')

    def check_retirement(self, expected):
        self.fixture(238)
        fresh = self.start_ci()
        fresh.update(status='completed', conclusion='success')
        self.now += 21

        def revoke(args, budget):
            response = self.api(args, budget)
            if '/actions/' in args[-1]:
                revision = self.read()['revision']
                if expected == 'cancelled':
                    self.store.cancel(self.rid, expected_revision=revision)
                else:
                    self.store.abort_wait(self.rid, TASK, self.key, expected_revision=revision, reason='test abort')
            return response

        with patch.object(dev_ci, 'read_gh_bytes', revoke):
            self.host.sweep()
        self.host.close()
        self.host = self.new_host()
        self.host.sweep()
        if self.rows('external_operation_finished') or self.journal.pending_wakes():
            self.fail('Revoked operation completed or left a wake pending')
        audit = self.journal.retirement(self.key)
        if not audit or audit[0] != expected:
            self.fail(f'Expected {expected} retirement, got {audit}')
        self.deliver.assert_not_called()
        self.sent.assert_called_once()
        self.merge.assert_not_called()

    def test_cancel_during_observation_retires_wake(self):
        self.check_retirement('cancelled')

    def test_abort_during_observation_fences_terminal_wake(self):
        self.check_retirement('aborted')
        if 'approval changed' not in self.dispatch({'merge': True}).get('error', ''):
            self.fail('Aborted wait bypassed the pin')
        self.deliver.assert_not_called()
        self.sent.assert_called_once()
        self.merge.assert_not_called()

    def test_green_attempt_cannot_be_substituted_after_wake(self):
        fresh = self.succeed()
        self.runs.append(dict(fresh, id=self.after + 3))
        fresh['run_attempt'] = 2
        if self.dispatch({}).get('state') != 'ready_ci_not_verified':
            self.fail('A different green run or attempt satisfied readback')
        if self.dispatch({'merge': True}).get('state') != 'github_checks_pending_or_blocked':
            self.fail('Unverified attempt was not blocked')
        if len(self.rows('external_operation_started')) != 1:
            self.fail('Wait rearmed')
        self.merge.assert_not_called()

    def test_new_approval_or_node_invalidates_pin(self):
        self.succeed()
        self.pull['node_id'] = 'another'
        if 'node changed' not in self.dispatch({'merge': True}).get('error', ''):
            self.fail('Node change accepted')
        self.pull['node_id'] = 'PR_fixture'
        approval = dict(kind='checkout', task_name='acceptance', action='success', to='S', metadata={'call_id': 'new'})
        self.store.commit(self.rid, expected_revision=self.read()['revision'], decision=approval, task_states={})
        if 'approval changed' not in self.dispatch({'merge': True}).get('error', ''):
            self.fail('New approval inherited a previous CI wait')
        self.sent.assert_called_once()
        self.merge.assert_not_called()

    def test_ambiguous_merge_reply_never_repeats_write(self):
        self.succeed()
        self.merge.side_effect = pipe.gh.TransientNetworkError('simulated response loss')
        first = self.dispatch({'merge': True})
        second = self.dispatch({'merge': True})
        if 'error' not in first or 'Earlier merge' not in second.get('error', ''):
            self.fail(str((first, second)))
        self.sent.assert_called_once()
        self.merge.assert_called_once()
        if len(self.rows('external_operation_started')) != 1:
            self.fail('A second wait was created')

    def test_unrelated_pending_or_manual_mode_never_arms(self):
        self.fixture(239)
        self.pull['draft'] = False
        if self.dispatch({'merge': True}).get('state') != 'github_checks_pending_or_blocked':
            self.fail('Expected pending PR')
        if self.rows('external_operation_started'):
            self.fail('Armed without an owned Ready intent')
        self.fixture(238)
        manual = dict(MODE, landing_mode='manual')
        self.accepted['landing_policy'] = manual
        with patch.object(pipe.landing, 'development_policy', return_value=manual):
            if self.dispatch({'merge': True}).get('state') != 'manual_landing_required':
                self.fail('Changed manual landing')
        if self.rows('external_operation_started'):
            self.fail('Manual landing armed a direct wait')
        self.merge.assert_not_called()
