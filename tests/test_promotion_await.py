"""Real Run, AwaitEngine and native wake; fixtures only at provider I/O."""

import json
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from evolis.adapters.hermes.external_await import ExternalAwait
from evolis.connectors.github.ci_observer import GitHubReadError
from evolis.connectors.github.release_observer import FIXED_CD, READY_CI, READY_TITLE, ReleaseObserver
from evolis.core.assets.asset_install import CAPABILITIES, AssetManager
from evolis.core.await_engine import AwaitStore
from evolis.core.checkout import BUILTIN_ACCEPTANCE, Checkout
from evolis.core.continuation import Continuation
from evolis.core.query import Queries
from evolis.core.session_binding import Caller, SessionBinding
from evolis.core.task_tools import dispatch_task_tool
from evolis.surfaces.dashboard.dashboard_runs import run_diagnostics
from evolis.surfaces.dashboard_api.read_delegation import queued_delegation
from evolis.workflows.release_promote import landing_gate, release_promotion

REPO = 'HuAzurestar/hermes-evolis'
HEAD, BASE, MERGE = (c * 40 for c in 'abc')
PR = 42
TASK = 'land-promote'
WORKFLOW = 'evolis-release-promote'
TOOL = 'evolis_land_promote'


class PromotionAwaitTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        AssetManager(self.root).mutate('add', WORKFLOW)
        self.service = SessionBinding(self.root)
        self.caller = Caller('fixture', 'agent:main:local:dm:fixture')
        control = {'binding': {'session_id': self.caller.session_id, 'session_key': self.caller.session_key,
                               'binding_id': 'owner'}, 'claims': {}, 'execution_allowed': True}
        workspace = {'worktree': str(self.root), 'repo_dir': str(self.root), 'base_sha': BASE}
        with patch('evolis.run_store.create_workspace', return_value=workspace):
            run = self.service.store.create(WORKFLOW, CAPABILITIES, control=control)
        self.rid = run['run_id']
        states = {key: 'S' for key in run['task_states']}
        states[TASK] = 'P'
        self.service.store.commit(self.rid, expected_revision=0, decision={'kind': 'fixture'}, task_states=states)
        if not Checkout(self.service, BUILTIN_ACCEPTANCE).submit(self.caller, TASK, 'claim')['accepted']:
            self.fail('Fixture did not acquire the original landing claim')
        self.now = 100.0
        self.deliver = Mock(return_value=True)
        self.external = self.host()
        self.facts = dict(repository=REPO, pr_number=PR, head_sha=HEAD, base_sha=BASE, base_branch='develop')
        self.pull = dict(number=PR, draft=False, state='open', merged=False, head={'sha': HEAD},
                         base={'sha': BASE, 'ref': 'develop'})
        self.runs = []

    def host(self):
        host = ExternalAwait(self.service, self.deliver, lambda: True, clock=lambda: self.now)
        self.addCleanup(host.close)
        return host

    def read(self):
        return self.service.store.read(self.rid)

    def arm(self, kind):
        snapshot = self.read()
        scope = dict(task_name=TASK, claim_id=snapshot['control']['claims'][TASK]['claim_id'], binding_id='owner')
        if kind == READY_CI:
            self.service.store.commit(self.rid, expected_revision=snapshot['revision'], task_states={},
                                      decision=dict(kind='delivery_write_intent', tool_name=TOOL,
                                                    write_key='ready:' + HEAD,
                                                    ready_after=10, call_id='ready-call',
                                                    ready_scope={'candidate': self.facts}, **scope))
            result = dict(self.facts, state='awaiting_ready_release_ci', draft=False)
        else:
            result = dict(self.facts, state='fixed_tag_pending', merge_sha=MERGE, version='0.3.42')
        with (patch('evolis.core.task_tools.bound_worktree', return_value=self.root),
              patch.object(release_promotion, 'execute', return_value=result) as handler):
            reply = dispatch_task_tool(self.service, self.caller, TASK, TOOL, {}, turn_id='origin',
                                       external=self.external)
        handler.assert_called_once()
        if reply.get('task_state') != 'Q':
            self.fail(f'Landing did not enter Q: {reply}')
        receipt, op = self.read()['decisions'][-2:]
        if (receipt['kind'], receipt['call_id']) != ('task_tool_finished', reply['call_id']):
            self.fail(f'Unmatched landing receipt: {receipt}')
        if (op['kind'], op['operation_id']) != ('external_operation_started', reply['operation_id']):
            self.fail(f'Unexpected wait after the landing receipt: {op}')
        return op

    def api(self, args, _budget):
        path = args[-1]
        if path.endswith(f'/pulls/{PR}'):
            return json.dumps(self.pull).encode()
        if '/actions/workflows/release-' in path:
            return json.dumps(dict(total_count=len(self.runs), workflow_runs=self.runs)).encode()
        raise AssertionError(f'Unexpected provider request: {path}')

    def ci_run(self, rid, title, status='completed', conclusion: str | None = 'success'):
        return dict(id=rid, run_attempt=1, display_title=title, head_sha=HEAD, event='pull_request',
                    pull_requests=[self.pull], status=status, conclusion=conclusion)

    def test_ready_restart_keeps_selected_attempt_and_wakes_original_claim_once(self):
        op = self.arm(READY_CI)
        old = self.ci_run(10, READY_TITLE)
        edited = self.ci_run(12, 'Evolis Release CI: edited')
        fresh = self.ci_run(11, READY_TITLE, 'in_progress', None)
        self.runs = [old, edited, fresh]
        with patch('evolis.adapters.hermes.promotion_await.ReleaseObserver',
                   side_effect=lambda kind: ReleaseObserver(kind, self.api)):
            self.external.sweep()
            engine_store = AwaitStore.for_profile(self.root)
            state = engine_store.read(op['operation_id'])
            if state.identity != {'actions_run_id': '11', 'actions_attempt': '1'}:
                self.fail(f'Wrong event or stale attempt selected: {state.identity}')
            self.external.close()
            self.external = self.host()
            for _ in range(5):
                self.now += 21
                self.external.sweep()
                if self.read()['task_states'][TASK] != 'Q':
                    self.fail('A running check left Q before a terminal observation')
            self.deliver.assert_not_called()
            fresh.update(status='completed', conclusion='success')
            self.now += 21
            self.external.sweep()
            self.deliver.assert_called_once()
            token = self.deliver.call_args.args[0]
            wake = Continuation(self.service, self.deliver).consume(self.caller, 'wake', token)
            if wake is None:
                self.fail('Native wake was not consumed')
            if 'ci_passed' not in wake['context'] or TOOL not in wake['context']:
                self.fail(f'Wake does not resume the original landing: {wake}')
            self.now += 100
            self.external.sweep()
            self.deliver.assert_called_once()
        result = self.read()
        rows = [r for r in result['decisions'] if r['kind'] == 'external_operation_finished']
        if len(rows) != 1 or any(rows[0][k] != op[k] for k in ('operation_id', 'claim_id', 'binding_id')):
            self.fail(f'Expected exactly one completion for the original claim: {rows}')
        if result['task_states'][TASK] != 'R' or engine_store.pending_wakes():
            self.fail('Wake did not transfer exclusively from the engine to the Run')

    def test_cd_failure_bound_to_landed_push(self):
        op = self.arm(FIXED_CD)
        self.pull.update(state='closed', merged=True, merge_commit_sha=MERGE)
        self.runs = [dict(id=99, run_attempt=1, head_sha=MERGE, head_branch='develop', event='push',
                          status='completed', conclusion='failure')]
        with patch('evolis.adapters.hermes.promotion_await.ReleaseObserver',
                   side_effect=lambda kind: ReleaseObserver(kind, self.api)):
            self.external.sweep()
        state = AwaitStore.for_profile(self.root).read(op['operation_id'])
        if state.readback is None:
            self.fail('Expected a durable terminal result')
        if (state.readback.cause, state.readback.identity['actions_run_id']) != ('cd_failed', '99'):
            self.fail(f'Failure was not bound to the CD push: {state.readback}')

    def test_network_retry_breaker_is_bounded(self):
        op = self.arm(READY_CI)
        unavailable = Mock(side_effect=GitHubReadError('timeout'))
        with patch('evolis.adapters.hermes.promotion_await.ReleaseObserver',
                   side_effect=lambda kind: ReleaseObserver(kind, unavailable)):
            for _ in range(8):
                self.external.sweep()
                self.now += 5
        state = AwaitStore.for_profile(self.root).read(op['operation_id'])
        if state.readback is None:
            self.fail('Expected a durable terminal result')
        if (state.readback.outcome, state.readback.cause) != ('degraded', 'github_unreachable'):
            self.fail(f'Network degradation lost its cause: {state.readback}')
        if (unavailable.call_count, len(state.readback.errors)) != (4, 4):
            self.fail('Expected the first failure and exactly three recorded retries')

    def test_old_same_sha_and_wrong_event_never_start_ready_wait(self):
        op = self.arm(READY_CI)
        self.runs = [self.ci_run(10, READY_TITLE), self.ci_run(11, 'Evolis Release CI: edited')]
        with patch('evolis.adapters.hermes.promotion_await.ReleaseObserver',
                   side_effect=lambda kind: ReleaseObserver(kind, self.api)):
            self.external.sweep()
            self.now += 61
            self.external.sweep()
        result = next(d for d in self.read()['decisions'] if d['kind'] == 'external_operation_finished')
        if (result['operation_id'], result['result']['cause']) != (op['operation_id'], 'ci_not_triggered'):
            self.fail(f'Stale CI was accepted as a new Ready check: {result}')

    def test_attempt_replacement_fails_closed(self):
        op = self.arm(READY_CI)
        self.runs = [self.ci_run(11, READY_TITLE, 'in_progress', None)]
        with patch('evolis.adapters.hermes.promotion_await.ReleaseObserver',
                   side_effect=lambda kind: ReleaseObserver(kind, self.api)):
            self.external.sweep()
            self.now += 21
            self.runs[0].update(run_attempt=2, status='completed', conclusion='success')
            self.external.sweep()
        row = next(d for d in self.read()['decisions'] if d['kind'] == 'external_operation_finished')
        if (row['operation_id'], row['result']['cause'], row['result']['identity']['actions_attempt']) != (
                op['operation_id'], 'check_attempt_changed', '1'):
            self.fail(f'Replaced attempt was not rejected against its original identity: {row}')

    def test_missing_ready_title_is_not_success(self):
        run = self.ci_run(11, READY_TITLE)
        del run['display_title']
        checks = Mock(return_value=True)
        candidate = landing_gate.CandidateCI(self.root, self.facts, Mock(return_value=run), Mock())
        selected, pending = landing_gate.ready_ci(self.read(), candidate, [{'ready_after': 10}], self.pull, checks)
        if pending is None or selected is not None:
            self.fail('Missing event title cannot identify the Ready run')
        if pending['state'] != 'awaiting_ready_release_ci':
            self.fail(f'Expected the exact Ready event: {pending}')
        checks.assert_not_called()

    def test_disconnect_after_journal_commit_recovers_without_provider_replay(self):
        op = self.arm(READY_CI)
        self.runs = [self.ci_run(11, READY_TITLE)]

        def disconnect(args, budget):
            data = self.api(args, budget)
            if '/actions/' in args[-1]:
                self.external.close()
            return data

        journal = AwaitStore.for_profile(self.root)
        with patch('evolis.adapters.hermes.promotion_await.ReleaseObserver',
                   side_effect=lambda kind: ReleaseObserver(kind, disconnect)):
            self.external.sweep()
        self.deliver.assert_not_called()
        if self.read()['task_states'][TASK] != 'Q' or journal.read(op['operation_id']).readback is None:
            self.fail('Expected durable evidence before the disconnected host could publish it')
        self.external = self.host()
        with patch.object(ReleaseObserver, 'observe', side_effect=AssertionError('Unexpected replay')):
            self.external.sweep()
        self.deliver.assert_called_once()
        if journal.pending_wakes() or self.read()['task_states'][TASK] != 'R':
            self.fail('Reconnected host did not recover the terminal result')

    def test_candidate_drift_rejected_before_workflow_lookup(self):
        op = self.arm(READY_CI)
        for ref in ('head', 'base'):
            original = self.pull[ref]
            if not isinstance(original, dict):
                self.fail(f'Invalid fixture for {ref}')
            pull = {**self.pull, ref: {**original, 'sha': 'd' * 40}}
            request = Mock(return_value=json.dumps(pull).encode())
            observed = ReleaseObserver(READY_CI, request).observe(op['target'], budget=10)
            request.assert_called_once()
            if (observed.status, observed.cause) != ('mid_failed', f'pr_{ref}_changed'):
                self.fail(f'Unexpected result for changed {ref}: {observed}')

    def observe_ready(self):
        self.runs = [self.ci_run(10, READY_TITLE), self.ci_run(11, READY_TITLE),
                     self.ci_run(12, 'Evolis Release CI: edited')]
        with patch('evolis.adapters.hermes.promotion_await.ReleaseObserver',
                   side_effect=lambda kind: ReleaseObserver(kind, self.api)):
            self.external.sweep()

    def test_crash_before_ack_and_restart_before_turn_consumption(self):
        op = self.arm(READY_CI)
        journal = AwaitStore.for_profile(self.root)
        with patch.object(AwaitStore, 'acknowledge_wake', side_effect=OSError('interrupted')):
            self.observe_ready()
        if self.read()['task_states'][TASK] != 'R' or len(journal.pending_wakes()) != 1:
            self.fail('Expected a ledger handoff without journal ACK')
        self.external.close()
        self.external = self.host()
        with patch.object(ReleaseObserver, 'observe', side_effect=AssertionError('provider replay')):
            self.external.sweep()
            self.deliver.assert_called_once()
            token = self.deliver.call_args.args[0]
            self.external.close()
            self.external = self.host()
            self.now += 600
            self.external.sweep()
            self.deliver.assert_called_once()
        if journal.pending_wakes() or journal.retirement(op['operation_id']):
            self.fail('Matching durable receipt was not acknowledged')
        if not Continuation(self.service, self.deliver).consume(self.caller, 'recovered', token):
            self.fail('Accepted token did not remain consumable by the original Turn')
        if len([d for d in self.read()['decisions'] if d['kind'] == 'external_operation_finished']) != 1:
            self.fail('Duplicate Run completion')

    def test_ended_session_observes_but_holds_q_until_original_reconnect(self):
        op = self.arm(READY_CI)
        self.caller = Caller(self.caller.session_id, 'agent:main:telegram:dm:1')
        self.service.run(self.caller, {'run_id': self.rid}, CAPABILITIES)
        self.service.finalize_session(self.caller.session_id)
        self.observe_ready()
        journal = AwaitStore.for_profile(self.root)
        if [w.await_id for w in journal.pending_wakes()] != [op['operation_id']]:
            self.fail('Disconnected non-local session must retain its completed journal entry')
        self.check_labels('Release CI')
        self.deliver.assert_not_called()
        self.service.run(self.caller, {'run_id': self.rid}, CAPABILITIES)
        with patch.object(ReleaseObserver, 'observe', side_effect=AssertionError('unexpected replay')):
            self.external.sweep()
        self.deliver.assert_called_once()
        if journal.pending_wakes() or self.read()['task_states'][TASK] != 'R':
            self.fail('Original Session failed to resume')

    def check_labels(self, expected):
        run = Queries(self.root).run_show(self.rid)
        observed = run['state'], run['execution_state'], run['execution_reason']
        if observed != ('Q', 'awaiting', 'outstanding_operation'):
            self.fail('The CLI lost the committed wait')
        card = queued_delegation(None, self.read(), SimpleNamespace(**run))
        if card is None or expected not in card.target or expected not in run_diagnostics(run, '', {}):
            self.fail('Dashboard wait labels disagree with the provider target')

    def test_cd_wait_labels(self):
        self.arm(FIXED_CD)
        self.check_labels('Release CD')

    def test_restart_after_q_and_slow_check_freezes_continuations(self):
        op = self.arm(READY_CI)
        self.external.close()
        self.external = self.host()
        self.runs = [self.ci_run(11, READY_TITLE, 'in_progress', None)]
        continuation = Continuation(self.service, self.deliver)
        before = self.read()['revision']
        with patch('evolis.adapters.hermes.promotion_await.ReleaseObserver',
                   side_effect=lambda kind: ReleaseObserver(kind, self.api)):
            for i in range(5):
                self.now += 21
                self.external.sweep()
                continuation.finish(self.caller, f'idle-{i}')
        self.deliver.assert_not_called()
        state = AwaitStore.for_profile(self.root).read(op['operation_id'])
        if (state.started_at, state.spec.target, state.spec.timeout) != (op['started_at'], op['target'], 1800):
            self.fail('Restart changed the original target or budget')
        if self.read()['revision'] != before or state.due_at <= self.now:
            self.fail('An active wait consumed idle budget or lost the next observation')
        self.runs[0].update(status='completed', conclusion='success')
        self.now += 21
        self.external.sweep()
        self.deliver.assert_called_once()

    def late_result(self, action):
        op = self.arm(READY_CI)
        journal = AwaitStore.for_profile(self.root)
        store = self.service.store
        self.runs = [self.ci_run(11, READY_TITLE)]

        def fence(args, budget):
            data = self.api(args, budget)
            if '/actions/' in args[-1]:
                action(store, op, self.read()['revision'])
            return data

        with patch('evolis.adapters.hermes.promotion_await.ReleaseObserver',
                   side_effect=lambda kind: ReleaseObserver(kind, fence)):
            self.external.sweep()
        if not journal.pending_wakes():
            self.fail('Expected a late terminal observation')
        self.external.close()
        self.external = self.host()
        self.external.sweep()
        self.deliver.assert_not_called()
        audit = journal.retirement(op['operation_id'])
        if not audit or journal.pending_wakes() or not journal.read(op['operation_id']).readback:
            self.fail('Missing late-result audit or orphaned wake')
        if any(d['kind'] == 'external_operation_finished' for d in self.read()['decisions']):
            self.fail('Late observation falsely completed the Run')
        return audit[0]

    def test_stop_during_read(self):
        def stop(store, _op, rev):
            store.set_execution(self.rid, allowed=False, expected_revision=rev)
        if self.late_result(stop) != 'stopped':
            self.fail('Missing stop fence')

    def test_abort_and_takeover_during_read(self):
        def abort(store, op, rev):
            store.abort_wait(self.rid, TASK, op['operation_id'], expected_revision=rev, reason='test')
            self.service.takeover(self.rid, 'successor', expected_revision=self.read()['revision'])
        if self.late_result(abort) != 'aborted':
            self.fail('Aborted operation reached the new binding')

    def test_cancel_during_read(self):
        def cancel(store, _op, rev):
            store.cancel(self.rid, expected_revision=rev)
        if self.late_result(cancel) != 'cancelled':
            self.fail('Missing cancellation fence')

    def test_post_wake_merge_revalidates_ready_attempt_even_on_retry(self):
        self.arm(READY_CI)
        self.observe_ready()
        self.deliver.assert_called_once()
        if not Continuation(self.service, self.deliver).consume(self.caller, 'wake', self.deliver.call_args.args[0]):
            self.fail('Original wake was not consumed')
        self.pull.update(mergeable=True, mergeable_state='clean')
        facts = dict(self.facts, branch='source', tree_sha=HEAD, version='0.3.42', verdict='PASS',
                     pr_url=f'https://github.com/{REPO}/pull/{PR}',
                     policy={'repository': REPO, 'base_branch': 'develop'})
        snap = self.read()
        scope = dict(task_name=TASK, claim_id=snap['control']['claims'][TASK]['claim_id'], binding_id='owner')
        grant = release_promotion.approval(snap, 'merge', facts)
        snap['decisions'].append(dict(kind='task_tool_finished', status='ok', tool_name=TOOL, result=grant,
                                      call_id='offer', **scope))
        approved = dict(kind='clarify_result', development_approval='offer', approved_at=time.time() - 1900, **scope)
        snap['decisions'].append(approved)

        def github(_cwd, path):
            if path == 'user':
                return {'login': REPO.partition('/')[0]}
            return json.loads(self.api([path], 10))

        def land():
            return release_promotion.execute(self.root, snap, self.root, TOOL, {'merge': True}, Mock())

        def merge(*_):
            if send.call_count == 1:
                raise release_promotion.gh.TransientNetworkError('connection reset before write')
            self.pull.update(merged=True, state='closed', merge_commit_sha=MERGE)
            return {'merged': True}

        with (patch.object(release_promotion, '_origin', return_value=REPO),
              patch.object(release_promotion, 'prior', return_value=facts),
              patch.object(release_promotion, 'pr_facts', return_value=self.pull),
              patch.object(release_promotion, 'validate_head', return_value=(HEAD, HEAD)),
              patch.object(release_promotion, 'check_ci_tree') as tree,
              patch.object(release_promotion, '_verified_merge', return_value=MERGE),
              patch.object(release_promotion, 'tag_commit', return_value=None),
              patch('evolis.workflows.development.builtin_pipeline._merge_permission', return_value=True),
              patch.object(release_promotion.gh, '_gh', side_effect=github),
              patch.object(release_promotion.gh, '_merge_exact', side_effect=merge) as send):
            if land()['state'] != 'merge_approval_required':
                self.fail('CI success replaced an expired approval')
            approved['approved_at'] = time.time()
            self.runs[1]['run_attempt'] = 2
            if land()['state'] != 'release_ci_attempt_changed':
                self.fail('A rerun replaced the approved attempt')
            send.assert_not_called()
            self.runs[1]['run_attempt'] = 1
            self.runs[2]['conclusion'] = 'failure'
            expected = json.loads(json.dumps(self.runs[1]))
            if (land()['state'], send.call_count) != ('fixed_tag_pending', 2):
                self.fail('Newer edited run masked Ready during landing or retry')
            tree.assert_called_once_with(self.root, facts, expected)

    def test_changed_candidate_before_late_handoff_is_audited(self):
        op = self.arm(READY_CI)
        journal = AwaitStore.for_profile(self.root)
        with patch.object(self.service.store, 'commit', side_effect=OSError('lost Run commit')):
            self.observe_ready()
        stale = self.read()
        start = next(d for d in stale['decisions'] if d.get('operation_id') == op['operation_id']
                     and d['kind'] == 'external_operation_started')
        start['target']['head_sha'] = 'd' * 40
        with patch.object(self.service.store, 'read', return_value=stale):
            self.external.sweep()
        if journal.retirement(op['operation_id']) != ('target_or_scope_changed', stale['revision']):
            self.fail('Changed candidate was not quarantined')
        self.external.sweep()
        self.deliver.assert_not_called()
        if self.read()['task_states'][TASK] != 'Q':
            self.fail('A retired observation must not resume the original task')

    def test_ready_run_at_deadline_does_not_get_another_budget(self):
        op = self.arm(READY_CI)
        self.runs = [self.ci_run(11, READY_TITLE, 'in_progress', None)]
        with patch('evolis.adapters.hermes.promotion_await.ReleaseObserver',
                   side_effect=lambda kind: ReleaseObserver(kind, self.api)):
            self.external.sweep()
        self.external.close()
        self.external = self.host()
        self.now = op['started_at'] + 1800
        with patch.object(ReleaseObserver, 'observe', side_effect=AssertionError('deadline was extended')):
            self.external.sweep()
        row = next(d for d in self.read()['decisions'] if d['kind'] == 'external_operation_finished')
        if row['result']['cause'] != 'await_timeout' or row['operation_id'] != op['operation_id']:
            self.fail(f'Expected original deadline: {row["result"]}')
