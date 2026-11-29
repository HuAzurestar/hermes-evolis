from types import SimpleNamespace
import unittest

from evolis.dashboard_preview import run_items
from evolis.dashboard_runs import run_listing


class DashboardRunMetadataTests(unittest.TestCase):
    def setUp(self):
        self.active = dict(run_id='1' * 32, workflow_id='demo', revision=1,
                           created_at='2026-11-28T10:10:00Z', summary='Active <work>',
                           current_task='intake', task_states={'intake': 'B'}, state='B',
                           execution_allowed=True, control_state='active', display_status='等待输入')
        self.history = dict(self.active, run_id='2' * 32, summary='Finished session',
                            created_at='2026-11-28T11:10:00Z', execution_allowed=False,
                            control_state='session_ended', display_status='会话已结束（待恢复/接管）')
        self.rows = [self.history, self.active]

    def test_run_listing_search_and_activity_filters(self):
        def render(params):
            return run_listing(self.rows, params).decode('utf-8')

        all_runs = render({})
        self.assertIn('Active &lt;work&gt;</a></h2>', all_runs)
        self.assertIn('会话已结束（待恢复/接管）', all_runs)
        self.assertNotIn(self.history['run_id'], render({'activity': 'active'}))
        self.assertNotIn(self.history['run_id'], render({'state': 'B'}))
        self.assertNotIn(self.active['run_id'], render({'q': 'finished session'}))

    def test_preview_prioritizes_active_work_and_uses_control_label(self):
        queries = SimpleNamespace(run_list=lambda: {'runs': self.rows})
        html = run_items(queries, '/p/local')
        self.assertLess(html.index(str(self.active['run_id'])), html.index(str(self.history['run_id'])))
        self.assertIn('Active &lt;work&gt;</strong>', html)
        self.assertIn('status idle">会话已结束（待恢复/接管）', html)
        self.assertEqual(html.count('等待输入'), 1)
