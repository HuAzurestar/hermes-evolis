"""Check each read surface against one committed continuation snapshot."""
from typing import Any, cast

from evolis.core.query import Queries
from evolis.surfaces.dashboard.dashboard_runs import RunViews
from evolis.surfaces.dashboard_api import reads


def assert_stall_projection(test, snapshot, *, reason, message, activity, wait_cause, label='Stalled'):
    run_id = snapshot['run_id']
    queries = Queries(test.root)
    shown = queries.run_show(run_id)
    listed = cast('list[dict[str, Any]]', queries.run_list()['runs'])[0]
    for run in (shown, listed):
        test.assertEqual(run['display_status'], label)
        test.assertEqual(run['stalled_alert']['reason'], reason)
        test.assertNotIn('consecutive_idle_turns', run['stalled_alert'])
    views = RunViews(test.root, profile='dev')
    page = views.render('/runs/' + run_id)
    test.assertIn(f'<span class="status wait">{label}</span>'.encode(), page)
    test.assertNotIn('R · 执行中'.encode(), page)
    test.assertIn(message.encode(), page)
    test.assertIn(run_id.encode(), views.render('/runs', 'status=inactive'))
    test.assertNotIn(run_id.encode(), views.render('/runs', 'status=active'))
    detail = reads.get_run(views, run_id, {})
    test.assertEqual((detail.activity, detail.wait_cause, detail.pending_interaction),
                     (activity, wait_cause, None))
    test.assertEqual(reads.list_runs(views, {'status': 'active'}).items, [])
    test.assertEqual(reads.list_runs(views, {'status': 'inactive'}).items[0].activity, activity)
    test.assertEqual(queries.run_snapshot(run_id), snapshot)


def assert_active_projection(test, snapshot):
    test.assertNotIn('stalled_alert', Queries(test.root).run_show(snapshot['run_id']))
    views = RunViews(test.root, profile='dev')
    test.assertEqual(reads.list_runs(views, {'status': 'active'}).items[0].run_id, snapshot['run_id'])
