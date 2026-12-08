"""Exercise budget thresholds and the real Hermes hook / Dashboard projection."""

from datetime import datetime, timedelta, timezone
import unittest

from evolis.core.query import Queries
from evolis.core.work_budget import BUDGET_EVENT, BUDGET_PAUSE, sample_budget
from evolis.surfaces.dashboard.dashboard_runs import RunViews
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
                    timestamp=(self.now + timedelta(minutes=89)).isoformat())
        paused, event = self.sample([self.claim, wake], minutes=90)
        self.assertFalse(paused)
        self.assertNotEqual(event['kind'], BUDGET_EVENT)
        _, hard = self.sample([self.claim], errors=20)
        self.assertEqual(self.sample([self.claim, hard], minutes=90, turn='later'), (True, None))
        paused, event = self.sample([self.claim, hard, {'kind': 'run_stop'}, {'kind': 'run_resume'}], minutes=90)
        self.assertFalse(paused)
        self.assertNotEqual(event['kind'], BUDGET_EVENT)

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
        self.assertEqual(Queries(fixture.root).run_show(run_id)['display_status'], '等待人工恢复')
        views = RunViews(fixture.root, profile='dev')
        detail = reads.get_run(views, run_id, {})
        self.assertEqual((detail.activity, detail.wait_cause), ('awaiting_human', BUDGET_PAUSE))
        self.assertEqual(reads.list_runs(views, {'status': 'active'}).items, [])
        page = views.render('/runs/' + run_id)
        self.assertIn(b'Task budget exhausted', page)
        self.assertNotIn('R · 执行中'.encode(), page)
