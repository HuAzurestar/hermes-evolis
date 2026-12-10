"""Exercise budget thresholds and the real Hermes hook / Dashboard projection."""

from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import patch

from evolis.core.query import Queries
from evolis.core.run_store import RunConflictError
from evolis.core.work_budget import BUDGET_EVENT, BUDGET_PAUSE, BUDGET_RESET, reset_budget, sample_budget
from evolis.surfaces.dashboard.dashboard_runs import RunViews, matching_runs, order_runs
from evolis.surfaces.dashboard_api import reads
import test_continuation_host_signals as host_fixture


class WorkBudgetTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 8, tzinfo=timezone.utc)
        self.scope = dict(task_name='work', claim_id='claim', binding_id='binding', stop_revision=0)
        self.claim = dict(self.scope, kind='checkout', action='claim', timestamp=self.now.isoformat())

    def sample(self, decisions, *, minutes=0, errors=0, turn='current'):
        return sample_budget({'decisions': decisions}, self.scope, turn=turn,
                             now=self.now + timedelta(minutes=minutes), terminal_errors=errors)

    def test_soft_and_hard_time_events_and_revisions(self):
        for measure, soft, hard in [('seconds', ([], 30), ([], 60)),
                                    ('events', ([dict(self.scope, kind='task_tool_finished')] * 119, 0),
                                     ([dict(self.scope, kind='task_tool_finished')] * 239, 0)),
                                    ('revisions', ([], 0), ([], 0))]:
            with self.subTest(measure=measure):
                cases = []
                for index, (rows, minutes) in enumerate((soft, hard)):
                    revisions = ([dict(self.scope, kind='checkout', action='revise', claim_id='old')] * (3 * (index + 1))
                                 if measure == 'revisions' else [])
                    cases.append(self.sample([*revisions, self.claim, *rows], minutes=minutes))
                for (paused, event), severity in zip(cases, ('soft', 'hard')):
                    self.assertEqual((paused, event['kind'], event['severity'], event['triggers']),
                                     (severity == 'hard', BUDGET_EVENT, severity, [measure]))

    def test_wait_time_is_excluded_and_operator_reset_clears_budget(self):
        wake = dict(self.scope, kind='interaction_result', **{'from': 'B', 'to': 'R'},
                    observed_at=(self.now + timedelta(minutes=89)).isoformat())
        paused, event = self.sample([self.claim, wake], minutes=90)
        self.assertFalse(paused)
        assert event is not None
        self.assertNotEqual(event['kind'], BUDGET_EVENT)
        _, timed = self.sample([self.claim, wake, event], minutes=119, turn='later')
        assert timed is not None
        self.assertEqual((timed['severity'], timed['triggers']), ('soft', ['seconds']))
        _, hard = self.sample([self.claim], errors=20)
        self.assertEqual(self.sample([self.claim, hard], minutes=90, turn='later'), (True, None))
        paused, event = self.sample([self.claim, hard, {'kind': 'run_stop'}, {'kind': 'run_resume'}], minutes=90)
        self.assertFalse(paused)
        assert event is not None
        self.assertNotEqual(event['kind'], BUDGET_EVENT)

    def test_post_resume_events_count_without_a_legacy_stop_fence(self):
        for count, severity in ((120, 'soft'), (240, 'hard')):
            with self.subTest(severity=severity):
                scope = {**self.scope, 'stop_revision': 17}
                legacy = dict(task_name='work', claim_id='claim', binding_id='binding', kind='task_tool_finished')
                rows = [self.claim, *([legacy] * 240), {'kind': 'run_stop'}, {'kind': 'run_resume'},
                        dict(legacy, late_after_stop=True), dict(legacy, late_after_takeover=True),
                        dict(legacy, stop_revision=16), dict(legacy, binding_id='other'), *([legacy] * count)]
                paused, event = sample_budget({'decisions': rows}, scope, turn='resumed', now=self.now,
                                              terminal_errors=0)
                assert event is not None
                self.assertEqual((paused, event['severity'], event['counts']['events']),
                                 (severity == 'hard', severity, count))

    def test_repeated_terminal_errors_pause_and_exclude_run_from_active_lists(self):
        fixture = host_fixture.HostSignalsTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        host, _ = fixture.host()
        read = fixture.start_continuation(host)
        for turn in ('soft', 'hard'):
            for index in range(10):
                for _ in range(2):  # A duplicate observation does not spend twice.
                    fixture.fire(host, 'post_tool_call', turn_id=turn, tool_call_id=f'{turn}-{index}',
                                 tool_name='terminal', status='ok', result={'exit_code': 1, 'output': 'hidden'})
            fixture.fire(host, 'post_llm_call', turn_id=turn, user_message='Look at the same task')
            receipt = [row for row in read()['decisions'] if row['kind'] == BUDGET_EVENT][-1]
            self.assertEqual((receipt['severity'], receipt['terminal_errors']), (turn, 10))
        paused = read()
        run_id = paused['run_id']
        fixture.fire(host, 'post_llm_call', turn_id='followup', user_message='What happened?')
        self.assertEqual(paused, read())
        self.assertEqual(paused['decisions'][-1]['stalled_alert']['reason'], BUDGET_PAUSE)
        queries = Queries(fixture.root)
        self.assertEqual(queries.run_show(run_id)['display_status'], '等待人工恢复')
        views = RunViews(fixture.root, profile='dev')
        detail = reads.get_run(views, run_id, {})
        self.assertEqual((detail.activity, detail.wait_cause), ('awaiting_human', BUDGET_PAUSE))
        self.assertEqual(reads.list_runs(views, {'status': 'active'}).items, [])
        for query in ('status=active', 'activity=active'):
            self.assertNotIn(run_id.encode(), views.render('/runs', query))
        self.assertIn(run_id.encode(), views.render('/runs', 'status=inactive'))
        listed, = queries.run_list()['runs']
        older_active = {**listed, 'run_id': 'active', 'created_at': '2025-01-01T00:00:00Z',
                        'display_status': '执行中', 'stalled_alert': None}
        self.assertEqual([row['run_id'] for row in order_runs([listed, older_active])], ['active', run_id])
        waiting_ci = {**older_active, 'wait_cause': 'ci_not_triggered'}
        self.assertEqual(matching_runs([waiting_ci], {'status': 'active'}), [])
        page = views.render('/runs/' + run_id)
        self.assertIn(b'Task budget exhausted', page)
        self.assertNotIn('R · 执行中'.encode(), page)

    def test_reset_cas_preserves_control_clears_alert_and_restarts_window(self):
        fixture = host_fixture.HostSignalsTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        host, _ = fixture.host()
        read = fixture.start_continuation(host)
        current = read()
        queries = Queries(fixture.root)
        control = current['control']
        scope = dict(task_name='A', claim_id=control['claims']['A']['claim_id'],
                     binding_id=control['binding']['binding_id'], stop_revision=control.get('stop_revision'))
        run_id = current['run_id']
        hard = dict(scope, kind=BUDGET_EVENT, severity='hard', timestamp=self.now.isoformat())
        warning = dict(scope, kind='stalled_alert', stalled_alert={'reason': BUDGET_PAUSE})
        before = queries.store.commit(run_id, expected_revision=current['revision'], task_states={},
                                      decision=hard, followup=warning)
        self.assertEqual(queries.run_show(run_id)['execution_reason'], BUDGET_PAUSE)
        with self.assertRaises(RunConflictError):
            reset_budget(queries.store, run_id, expected_revision=current['revision'])
        with patch('evolis.run_store._publish', side_effect=OSError('disk failure')):
            with self.assertRaises(OSError):
                reset_budget(queries.store, run_id, expected_revision=before['revision'])
        self.assertEqual(read(), before)
        reply = reset_budget(queries.store, run_id, expected_revision=before['revision'])
        after = read()
        self.assertEqual(reply['revision'], after['revision'])
        self.assertEqual(after['control'], before['control'])
        self.assertEqual(after['task_states'], before['task_states'])
        self.assertEqual([row['kind'] for row in after['decisions'][-2:]], [BUDGET_RESET, 'stalled_alert_cleared'])
        shown = queries.run_show(run_id)
        self.assertEqual((shown['execution_state'], shown['execution_reason']), ('paused_ghost', 'no_execution_lease'))
        self.assertNotIn('stalled_alert', shown)
        self.assertEqual([row['kind'] for row in queries.events(run_id)['events'][-2:]],
                         [BUDGET_RESET, 'stalled_alert_cleared'])
        now = datetime.fromisoformat(after['decisions'][-2]['observed_at'])
        paused, sample = sample_budget(after, scope, turn='fresh', now=now, terminal_errors=1)
        self.assertFalse(paused)
        assert sample is not None
        self.assertEqual(sample['terminal_errors'], 1)
        with self.assertRaisesRegex(ValueError, 'No triggered work budget'):
            reset_budget(queries.store, run_id, expected_revision=after['revision'])
