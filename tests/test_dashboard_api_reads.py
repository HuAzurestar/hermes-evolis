"""Read projection regression coverage against committed Profile data."""
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase

import test_dashboard_runs as legacy

from evolis.core.checkout import Checkout
from evolis.core.interaction import begin_interaction
from evolis.core.query import QueryNotFound
from evolis.core.session_binding import SessionBinding
from evolis.core.trajectory.trajectory import TrajectoryStore
from evolis.surfaces.dashboard.dashboard_runs import RunViews
from evolis.surfaces.dashboard_api import reads


class DashboardReadTests(TestCase):
    root: Path
    checkout: Checkout
    binding: SessionBinding
    setUp = legacy.DashboardRunTests.setUp
    create = legacy.DashboardRunTests.create

    def test_list_page_scope_and_latest_exact_revision(self):
        _, first = self.create(1)
        _, second = self.create(2)
        views = RunViews(self.root, profile='dev')
        self.assertEqual({row.run_id for row in reads.list_runs(views, {'status': 'active'}).items}, {first, second})
        page = reads.list_runs(views, {'limit': 1})
        rest = reads.list_runs(views, {'cursor': page.next_cursor})
        self.assertEqual({page.items[0].run_id, rest.items[0].run_id}, {first, second})
        self.assertIsNone(rest.next_cursor)
        with self.assertRaises(ValueError):
            reads.list_runs(views, {'status': 'active', 'cursor': page.next_cursor})
        with self.assertRaises(ValueError):
            reads.list_runs(RunViews(self.root, profile='other'), {'cursor': page.next_cursor})
        detail = reads.get_run(views, first, {})
        self.assertEqual(reads.get_run(views, first, {'revision': detail.revision}), detail)
        with self.assertRaises(QueryNotFound):
            reads.get_run(views, first, {'revision': detail.revision + 100})
        self.assertNotIn('session', detail.model_dump_json())

    def test_interaction_and_preview_redaction(self):
        actor, run_id = self.create(1)
        self.checkout.submit(actor, 'A', 'claim')
        store = self.binding.store
        snap = store.read(run_id)
        begin_interaction(store, run_id, expected_revision=snap['revision'], task_name='A',
                          claim_id=snap['control']['claims']['A']['claim_id'], turn_id='local-turn',
                          call_id='local-call', reason='Select environment', mode='question', questions=[
                              dict(question='Which environment?', kind='single_select', choices=['dev', 'demo']),
                          ])
        views = RunViews(self.root, profile='dev')
        detail = reads.get_run(views, run_id, {})
        self.assertEqual(detail.activity, 'awaiting_human')
        assert detail.pending_interaction is not None
        self.assertEqual(detail.pending_interaction.kind, 'input')
        self.assertNotIn('local-turn', detail.model_dump_json())
        self.assertEqual(reads.list_runs(views, {'state': 'B', 'status': 'inactive'}).items[0].run_id, run_id)
        preview = RunViews(self.root, scope='/p/dev', platform_preview=True)
        self.assertIsNone(reads.get_run(preview, run_id, {}).pending_interaction)
        dash = SimpleNamespace(running_version='0.4.0', server_port=13579)
        self.assertEqual(reads.system(views, dash).ports[0].port, 13579)
        self.assertEqual(reads.system(preview, dash).ports, [])

    def test_false_running_is_inactive_and_has_exact_insights_drilldown(self):
        actor, run_id = self.create(1)
        self.checkout.submit(actor, 'A', 'claim')
        store = self.binding.store
        snapshot = store.read(run_id)
        scope = dict(task_name='A', **snapshot['control']['claims']['A'])
        alert = dict(task_name='A', consecutive_idle_turns=2, timestamp='2026-11-30T12:34:56+00:00',
                     reason='heat_approval_not_requested')
        committed = store.commit(run_id, expected_revision=snapshot['revision'], task_states={},
                                 decision=dict(kind='stalled_alert', stalled_alert=alert, **scope))
        views = RunViews(self.root, profile='dev')
        detail = reads.get_run(views, run_id, {})
        self.assertEqual((detail.activity, detail.wait_cause, detail.pending_interaction),
                         ('awaiting_human', 'host_approval_timeout', None))
        self.assertEqual(reads.list_runs(views, {'status': 'active'}).items, [])
        health = reads.insights(views, {})
        self.assertEqual(health.silent_false_run_count, 1)
        ref = health.hotspots[0].drilldown[0]
        self.assertEqual((ref.run_id, ref.revision), (run_id, committed['revision']))
        self.assertEqual(reads.get_run(views, ref.run_id, {'revision': ref.revision}), detail)

    def test_event_order_parent_order_redaction_and_read_only_log(self):
        _, run_id = self.create(1)
        views = RunViews(self.root, profile='dev')
        store = TrajectoryStore(self.root)
        at = datetime(2020, 1, 1, tzinfo=timezone.utc)
        event_ids = [store.append(track='agent', kind=kind, trajectory_id=run_id, run_id=run_id,
                                  observed_at=at.isoformat(), session_id='hidden-host', turn_id='hidden-turn',
                                  summary='private /home/user/path', payload={'raw': 'never-copy'})
                     for kind in ('tool.finished', 'other_event')]
        store.index.unlink()  # A read must not rebuild this replaceable index.
        raw = reads.trajectory_events(views, run_id, {})
        raw_ids = [event.event_id for event in raw.items if event.event_id in event_ids]
        self.assertEqual(raw_ids, sorted(event_ids))
        for marker in ('hidden-host', 'hidden-turn', 'private', 'never-copy'):
            self.assertNotIn(marker, raw.model_dump_json())
        tree = reads.trajectory_tree(views, run_id, {})
        prior = set()
        for node in tree.items:
            if node.parent_id:
                self.assertIn(node.parent_id, prior)
            prior.add(node.node_id)
        self.assertFalse(store.index.exists())
        page = reads.trajectory_events(views, run_id, {'limit': 1})
        with self.assertRaises(ValueError):
            reads.trajectory_tree(views, run_id, {'cursor': page.next_cursor})
        with self.assertRaises(QueryNotFound):
            reads.trajectory_events(views, 'f' * 32, {})

    def test_insights_bounds_and_visible_breakdowns(self):
        _, run_id = self.create(1)
        views = RunViews(self.root, profile='dev')
        store = TrajectoryStore(self.root)
        since = datetime(2020, 1, 1, tzinfo=timezone.utc)
        until = datetime(2020, 1, 2, tzinfo=timezone.utc)
        for identifier, at in ((run_id, since), (run_id, until), ('f' * 32, since)):
            store.append(track='agent', kind='llm.error', outcome='error', observed_at=at.isoformat(),
                         trajectory_id=identifier, run_id=identifier, agent_runtime='hermes', model='model-a',
                         session_id='private-host', error_kind='timeout_or_hang')
        result = reads.insights(views, {'since': since, 'until': until})
        self.assertEqual(result.runs_observed, 1)
        self.assertEqual(result.waste_rate, 1)
        self.assertEqual([(row.error_class, row.count) for row in result.error_classes], [('timeout', 1)])
        self.assertEqual({row.dimension for row in result.breakdowns}, {'workflow', 'model', 'agent_runtime'})
        self.assertEqual(result.friction_codes, [])
        self.assertNotIn('private-host', result.model_dump_json())
        with self.assertRaises(ValueError):
            reads.insights(views, {'since': until, 'until': until})
