"""Read projection regression coverage against committed Profile data."""
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from shutil import copytree
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import test_dashboard_runs as legacy
import test_external_await_roles as math

from evolis.connectors.multica.multica_integration import _bound_fingerprint, _load, save_config
from evolis.core.checkout import Checkout
from evolis.core.interaction import begin_interaction
from evolis.core.query import QueryNotFound
from evolis.core.session_binding import Caller, SessionBinding
from evolis.core.trajectory.trajectory import TrajectoryStore
from evolis.core.workflow import CapabilityRegistry
from evolis.surfaces.dashboard.dashboard_runs import RunViews
from evolis.surfaces.dashboard_api import reads
from evolis.surfaces.dashboard_api.read_common import safe_text


class DashboardReadTests(TestCase):
    root: Path
    checkout: Checkout
    registry: CapabilityRegistry
    binding: SessionBinding
    setUp = legacy.DashboardRunTests.setUp
    create = legacy.DashboardRunTests.create

    def test_session_targets_use_the_selected_profile_and_safe_config_fallback(self):
        root = self.root / 'profiles' / 'evolis'
        root.mkdir(parents=True)
        for name in ('workflow', 'task'):
            copytree(self.root / name, root / name)
        views = RunViews(root, profile='evolis')
        config = self.root / 'config.yaml'
        config.write_text('dashboard:\n  public_url: https://hermes.example/agent/\n')
        local = root / 'config.yaml'
        local.write_text('dashboard:\n  public_url: https://credential@example.test\n')
        binding = SessionBinding(root)
        for session_id in ('local-' + 'a' * 64, '20261208_123456_abcdef'):
            caller = Caller(session_id, f'agent:evolis:local:dm:{session_id}')
            run_id = binding.run(caller, {'workflow_name': 'demo'}, self.registry)['run_id']
            data = reads.get_run(views, run_id, {})
            listed = next(row for row in reads.list_runs(views, {}).items if row.run_id == run_id)
            for row in (data, listed):
                self.assertEqual(row.session_id, session_id)
                self.assertEqual(row.session_url, f'https://hermes.example/agent/chat?profile=evolis&resume={session_id}')
                self.assertEqual(row.resume_command, f'hermes --profile evolis --tui --resume {session_id}')
        config.write_text('dashboard:\n  public_url: https://hermes.example/path?private=query\n')
        row = reads.get_run(views, run_id, {})
        self.assertIsNone(row.session_url)
        self.assertIsNotNone(row.resume_command)
        foreign_id = 'local-' + 'b' * 64
        foreign = binding.run(Caller(foreign_id, 'external:other-host'),
                              {'workflow_name': 'demo'}, self.registry)['run_id']
        row = reads.get_run(views, foreign, {})
        self.assertEqual(row.session_id, foreign_id)
        self.assertIsNone(row.host_kind)
        self.assertIsNone(row.session_url)
        self.assertIsNone(row.resume_command)

    def test_run_identity_matches_committed_receipts_on_list_and_detail(self):
        _, run_id = self.create(1)
        store = self.binding.store
        snap = store.read(run_id)
        workspace = '12345678-1234-1234-1234-123456789000'
        issue_id = '12345678-1234-1234-1234-123456789001'
        issue_url = f'https://tracker.example.test/platform/demo/issues/{issue_id}'
        save_config(self.root, dict(enabled=True, default_connection='demo', connections={
            'demo': dict(label='Demo', server_url='https://tracker.example.test/platform', auth={'type': 'cli_profile'},
                         workspace_policy='allowlist', allowed_workspace_ids=[workspace])}))
        snap = store.commit(run_id, expected_revision=snap['revision'], task_states={}, summary='DEMO-12: API/UI',
                            decision=dict(kind='task_tool_finished', status='ok', tool_name='evolis_multica_issue_bind',
                                          multica_binding=dict(identifier='DEMO-12', issue_id=issue_id,
                                                               workspace_id=workspace, issue_url=issue_url,
                                                               connection='demo', repository='team/project')))
        for number, owner in ((12, 'team'), (13, 'wrong')):
            snap = store.commit(run_id, expected_revision=snap['revision'], task_states={}, decision=dict(
                kind='task_tool_finished', status='ok', tool_name='evolis_development_collaborate',
                result=dict(pr_number=number, pr_url=f'https://github.com/{owner}/project/pull/{number}')))
        views = RunViews(self.root, profile='dev')
        with patch('subprocess.run', side_effect=AssertionError('Dashboard GET ran a provider command')):
            page, detail = reads.list_runs(views, {}), reads.get_run(views, run_id, {})
        for row in (page.items[0], detail):
            self.assertEqual((row.summary, row.repository, row.session_id), ('DEMO-12: API/UI', 'team/project', 'session-1'))
            assert row.issue is not None
            self.assertEqual((row.issue.identifier, row.issue.url), ('DEMO-12', issue_url))
            self.assertEqual((row.pr_number, row.pr_url), (12, 'https://github.com/team/project/pull/12'))
            self.assertIsNotNone(row.status_label)
        preview = reads.get_run(RunViews(self.root, platform_preview=True), run_id, {})
        self.assertIsNone(preview.issue)
        self.assertIsNone(preview.session_id)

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
        self.assertEqual(detail.session_id, 'session-1')
        self.assertNotIn('session_key', detail.model_dump())

    def test_interaction_and_preview_redaction(self):
        actor, run_id = self.create(1)
        self.checkout.submit(actor, 'A', 'claim')
        store = self.binding.store
        snap = store.read(run_id)
        begin_interaction(store, run_id, expected_revision=snap['revision'], task_name='A',
                          claim_id=snap['control']['claims']['A']['claim_id'], turn_id='local-turn',
                          call_id='local-call', reason='时间/软预算熔断', mode='question', questions=[
                              dict(question='Which runtime?', kind='single_select', choices=['Claude Code/Pi', 'demo']),
                          ])
        views = RunViews(self.root, profile='dev')
        detail = reads.get_run(views, run_id, {})
        self.assertEqual(detail.activity, 'awaiting_human')
        assert detail.pending_interaction is not None
        self.assertEqual(detail.pending_interaction.kind, 'input')
        self.assertEqual(detail.pending_interaction.reason, '时间/软预算熔断')
        self.assertIn('Claude Code/Pi', detail.pending_interaction.model_dump()['questions'][0]['choices'])
        self.assertNotIn('local-turn', detail.model_dump_json())
        self.assertEqual(reads.list_runs(views, {'state': 'B', 'status': 'inactive'}).items[0].run_id, run_id)
        preview = RunViews(self.root, scope='/p/dev', platform_preview=True)
        self.assertIsNone(reads.get_run(preview, run_id, {}).pending_interaction)
        dash = SimpleNamespace(running_version='0.4.0', server_port=13579)
        self.assertEqual(reads.system(views, dash).ports[0].port, 13579)
        self.assertEqual(reads.system(preview, dash).ports, [])

    def test_interaction_with_repository_relative_paths_remains_answerable(self):
        actor, run_id = self.create(1)
        self.checkout.submit(actor, 'A', 'claim')
        store = self.binding.store
        snap = store.read(run_id)
        question = 'Update `src/evolis/contracts/dashboard_train.py`?'
        choices = ['docs/contracts/dashboard-openapi.v1.json', 'web/src/generated/dashboard-api.v1.ts']
        begin_interaction(store, run_id, expected_revision=snap['revision'], task_name='A',
                          claim_id=snap['control']['claims']['A']['claim_id'], turn_id='local-turn',
                          call_id='local-call', reason='Confirm contract files', mode='question',
                          questions=[dict(question=question, kind='single_select', choices=choices)])
        views = RunViews(self.root, profile='dev')
        detail = reads.get_run(views, run_id, {}).model_dump()
        self.assertIsNotNone(detail['pending_interaction'])
        self.assertTrue(detail['answerable'])
        self.assertIsNotNone(detail['waiting_since'])
        prompt, = detail['pending_interaction']['questions']
        self.assertEqual((prompt['question'], prompt['choices']), (question, choices))
        shortlisted, = reads.list_runs(views, {'sort': 'waiting_asc'}).items
        self.assertTrue(shortlisted.answerable)
        preview = reads.get_run(RunViews(self.root, scope='/p/dev', platform_preview=True), run_id, {})
        self.assertIsNone(preview.pending_interaction)
        self.assertFalse(preview.answerable)

    def test_interaction_text_still_rejects_paths_credentials_and_controls(self):
        for text in ('Open /Users/example', 'Read (/home/example/file)', 'See /var/log/app', 'Open ~/project',
                     'Open ~someone/project', r'Open C:\work', 'Open C:/work', 'Open ../project',
                     'Open file:///tmp/log', 'See https://example.test', 'Enter API token', 'Two\nlines'):
            with self.subTest(text=text):
                self.assertIsNone(safe_text(text))
        for text in ('Open work/project/file', 'Open work/config.yaml', './src/evolis/contracts/dashboard.py'):
            with self.subTest(text=text):
                self.assertEqual(safe_text(text), text)

    def test_approval_pages_order_current_waits_before_nonanswerable_blocks(self):
        store = self.binding.store

        def begin(n, mode, **spec):
            actor, run_id = self.create(n)
            self.checkout.submit(actor, 'A', 'claim')
            snap = store.read(run_id)
            begin_interaction(store, run_id, expected_revision=snap['revision'], task_name='A',
                              claim_id=snap['control']['claims']['A']['claim_id'], turn_id='local-turn',
                              call_id=f'wait-{n}', reason='Input needed', mode=mode, **spec)
            return run_id

        other = begin(1, 'env_secret', env_vars=[{'name': 'DEMO_KEY'}])
        question = dict(question='Continue?', kind='single_select', choices=['Continue', 'Stop'])
        first = begin(2, 'question', questions=[question])
        second = begin(3, 'question', questions=[question])
        views = RunViews(self.root, profile='dev')
        filters = dict(state='B', sort='waiting_asc', limit=1)
        page = reads.list_runs(views, filters)
        self.assertEqual((page.total, page.active, page.awaiting_human), (3, 0, 3))
        self.assertEqual(page.items[0].run_id, first)
        assert page.items[0].waiting_since is not None
        next_page = reads.list_runs(views, filters | {'cursor': page.next_cursor})
        self.assertEqual(next_page.items[0].run_id, second)
        assert next_page.items[0].waiting_since is not None
        self.assertLess(page.items[0].waiting_since, next_page.items[0].waiting_since)
        last = reads.list_runs(views, filters | {'cursor': next_page.next_cursor})
        self.assertEqual(last.items[0].run_id, other)
        self.assertIsNone(last.items[0].waiting_since)
        self.assertIsNone(last.next_cursor)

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

    def test_automation_budget_alert_does_not_offer_approval(self):
        actor, run_id = self.create(1)
        self.checkout.submit(actor, 'A', 'claim')
        store = self.binding.store
        snapshot = store.read(run_id)
        store.commit(run_id, expected_revision=snapshot['revision'], task_states={}, decision=dict(
            kind='stalled_alert', task_name='A', **snapshot['control']['claims']['A'],
            stalled_alert=dict(task_name='A', reason='automation_budget_exhausted')))
        views = RunViews(self.root, profile='dev')
        detail = reads.get_run(views, run_id, {})
        self.assertEqual((detail.activity, detail.wait_cause, detail.pending_interaction), ('stalled', None, None))
        page = views.render('/runs/' + run_id)
        self.assertIn(b'Automatic continuation budget exhausted.', page)
        self.assertNotIn(b'consecutive idle turns', page)

    def test_math_role_projects_verified_child_path_and_dispatch_attempt(self):
        fixture = math.RoleAwaitTests()
        self.addCleanup(fixture.doCleanups)
        binding, _, run_id = fixture.fixture('writer')
        root, store = binding.profile_root, binding.store
        workspace = '12345678-1234-1234-1234-123456789000'
        parent = '12345678-1234-1234-1234-123456789001'
        child = '12345678-1234-1234-1234-123456789002'
        server = 'https://tracker.example.test/platform'
        connection = dict(label='Example', server_url=server, auth={'type': 'cli_profile'})
        config = dict(enabled=True, default_connection='fixture', connections={'fixture': connection})
        save_config(root, config)
        snapshot = store.read(run_id)
        snapshot = store.commit(run_id, expected_revision=snapshot['revision'], task_states={}, decision=dict(
            kind='task_tool_finished', status='ok', tool_name='evolis_multica_issue_bind', task_name='writer',
            multica_binding=dict(connection='fixture', connection_fingerprint=_bound_fingerprint(_load(root), 'fixture'),
                                 workspace_id=workspace, issue_id=parent)))
        target = dict(workspace_id=workspace, parent_issue_id=parent, child_issue_id=child, role='writer',
                      round_number=3, attempt_number=2, write_key='hidden-role-key', child_identifier='DOC-12',
                      child_issue_path='/platform/sandbox/issues/DOC-12')
        control = snapshot['control']
        control['await'] = {'operation_id': 'math-wait'}
        store.commit(run_id, expected_revision=snapshot['revision'], task_states={'writer': 'Q'}, control=control,
                     decision=dict(kind='external_operation_started', task_name='writer', status='waiting',
                                   provider='math-role', operation_id='math-wait', target=target,
                                   **control['claims']['writer']))
        views = RunViews(root, profile='dev')
        with patch('subprocess.run', side_effect=AssertionError('Dashboard GET ran a provider command')):
            detail = reads.get_run(views, run_id, {})
        wait = detail.queued_delegation
        assert wait is not None
        self.assertEqual((wait.target, wait.issue_url, wait.retry_count),
                         ('Multica role: Writer', f'{server}/sandbox/issues/{child}', 1))
        self.assertNotIn('hidden-role-key', detail.model_dump_json())
        self.assertIsNone(reads.get_run(RunViews(root, scope='/p/dev', platform_preview=True), run_id,
                                        {}).queued_delegation)
        connection['server_url'] = 'https://new-tracker.example.test/platform'
        save_config(root, config)
        moved = reads.get_run(views, run_id, {}).queued_delegation
        assert moved is not None
        self.assertIsNone(moved.issue_url)

    def test_event_and_tree_pages_use_index_without_opening_log(self):
        _, run_id = self.create(1)
        views = RunViews(self.root, profile='dev')
        store = TrajectoryStore(self.root)
        at = datetime(2020, 1, 1, tzinfo=timezone.utc)
        event_ids = [store.append(track='agent', kind=kind, trajectory_id=run_id, run_id=run_id,
                                  observed_at=at.isoformat(), session_id='hidden-host', turn_id='hidden-turn',
                                  summary='private /home/user/path', payload={'raw': 'never-copy'},
                                  provider='test-provider', model='test-model', tool='test.tool', duration_ms=0,
                                  usage={'input_tokens': 4, 'output_tokens': 0})
                     for kind in ('tool.finished', 'host_approval_event')]
        # Neither endpoint needs raw JSONL or blobs when the index is present.
        with patch.object(TrajectoryStore, 'published_events', side_effect=AssertionError('GET read the log')):
            raw = reads.trajectory_events(views, run_id, {})
            tree = reads.trajectory_tree(views, run_id, {})
            page = reads.trajectory_events(views, run_id, {'limit': 1})
            rest = reads.trajectory_events(views, run_id, {'cursor': page.next_cursor})
            tree_page = reads.trajectory_tree(views, run_id, {'limit': 1})
            tree_rest = reads.trajectory_tree(views, run_id, {'cursor': tree_page.next_cursor})
        raw_ids = [event.event_id for event in raw.items if event.event_id in event_ids]
        self.assertEqual(raw_ids, sorted(event_ids))
        recorded = [event for event in raw.items if event.event_id in event_ids]
        self.assertEqual(len({event.turn_group for event in recorded}), 1)
        self.assertIn(recorded[0].turn_group, {node.node_id for node in tree.items if node.label == 'Turn'})
        approval = next(event for event in recorded if event.kind == 'host_approval_event')
        self.assertEqual(approval.summary, 'Host tool approval')
        self.assertEqual((approval.provider, approval.model, approval.tool), ('test-provider', 'test-model', 'test.tool'))
        self.assertEqual((approval.duration_ms, approval.input_tokens, approval.output_tokens), (0, 4, 0))
        self.assertEqual(page.items + rest.items, raw.items)
        self.assertEqual(tree_page.items + tree_rest.items, tree.items)
        for marker in ('hidden-host', 'hidden-turn', 'private', 'never-copy'):
            self.assertNotIn(marker, raw.model_dump_json())
        prior = set()
        for node in tree.items:
            if node.parent_id:
                self.assertIn(node.parent_id, prior)
            prior.add(node.node_id)
        with self.assertRaises(ValueError):
            reads.trajectory_tree(views, run_id, {'cursor': page.next_cursor})
        with self.assertRaises(QueryNotFound):
            reads.trajectory_events(views, 'f' * 32, {})

    def test_trajectory_get_does_not_rebuild_missing_index(self):
        _, run_id = self.create(1)
        views = RunViews(self.root, profile='dev')
        store = TrajectoryStore(self.root)
        store.append(track='agent', kind='tool.started', trajectory_id=run_id, run_id=run_id)
        store.index.unlink()
        for read in (reads.trajectory_events, reads.trajectory_tree):
            with self.assertRaises(OSError):
                read(views, run_id, {})
        self.assertFalse(store.index.exists())

    def test_tree_seeks_inside_group_then_resumes_root_order_after_rebuild(self):
        _, run_id = self.create(1)
        views = RunViews(self.root, profile='dev')
        store = TrajectoryStore(self.root)

        def event(second, *, turn=None):
            return store.append(track='agent', kind='tool.finished', trajectory_id=run_id, run_id=run_id,
                                observed_at=f'2020-01-01T00:00:{second:02d}Z', session_id='session', turn_id=turn)

        late = event(6, turn='turn')
        separate = event(4)
        early = event(2, turn='turn')  # Arrives last but establishes the root's position.
        first = reads.trajectory_tree(views, run_id, {'limit': 2})
        root, child = first.items
        self.assertEqual((root.parent_id, root.occurred_at.second), (None, 2))
        self.assertEqual((child.node_id, child.parent_id), (early, root.node_id))

        before = store.log.read_bytes()
        with closing(sqlite3.connect(store.index)) as db, db:
            db.execute('DROP TABLE tree_nodes')
            db.execute('PRAGMA user_version = 2')
        self.assertIn(early, {item.event_id for item in reads.trajectory_events(views, run_id, {}).items})
        with self.assertRaises(OSError):
            reads.trajectory_tree(views, run_id, {})
        with closing(sqlite3.connect(store.index)) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(), (2,))
        list(store.metadata_events(run_id=run_id))  # Replay committed log into the derived index.
        self.assertEqual(store.log.read_bytes(), before)
        following = reads.trajectory_tree(views, run_id, {'limit': 2, 'cursor': first.next_cursor})
        self.assertEqual([(node.node_id, node.parent_id) for node in following.items],
                         [(late, root.node_id), (separate, None)])

    def test_insights_bounds_and_visible_breakdowns(self):
        _, run_id = self.create(1)
        views = RunViews(self.root, profile='dev')
        store = TrajectoryStore(self.root)
        since = datetime(2020, 1, 1, tzinfo=timezone.utc)
        until = datetime(2020, 1, 2, tzinfo=timezone.utc)
        for identifier, at in ((run_id, since), (run_id, since), (run_id, until), ('f' * 32, since)):
            store.append(track='agent', kind='llm.error', outcome='error', observed_at=at.isoformat(),
                         trajectory_id=identifier, run_id=identifier, agent_runtime='hermes', model='model-a',
                         session_id='private-host', error_kind='timeout_or_hang')
        with patch.object(TrajectoryStore, 'published_events', side_effect=AssertionError('Insights read the log')):
            result = reads.insights(views, {'since': since, 'until': until})
        self.assertEqual(result.runs_observed, 1)
        self.assertEqual(result.waste_rate, 1)
        self.assertEqual([(row.error_class, row.count) for row in result.error_classes], [('timeout', 2)])
        self.assertEqual({row.dimension for row in result.breakdowns}, {'workflow', 'model', 'agent_runtime'})
        self.assertEqual(result.friction_codes, [])
        self.assertNotIn('private-host', result.model_dump_json())
        store.append(track='agent', kind='llm.usage', outcome='ok', observed_at=since.isoformat(),
                     trajectory_id=run_id, run_id=run_id, agent_runtime='hermes', model='model-a')
        updated = reads.insights(views, {'since': since, 'until': until})
        self.assertEqual(updated.waste_rate, 2 / 3)
        self.assertEqual([(row.error_class, row.count) for row in updated.error_classes], [('timeout', 2)])
        with self.assertRaises(ValueError):
            reads.insights(views, {'since': until, 'until': since})

    def test_insights_index_preserves_exact_friction_revision(self):
        _, run_id = self.create(1)
        views = RunViews(self.root, profile='dev')
        store = TrajectoryStore(self.root)
        revision = views.queries.run_snapshot(run_id)['revision']
        for observed_revision in (revision, revision + 1):
            store.append(track='evolis', kind='run.stalled_alert', trajectory_id=run_id, run_id=run_id,
                         payload={'revision': observed_revision, 'details': 'fixture' * 400})
        store.index.unlink()
        list(store.metadata_events(run_id=run_id))  # Raw blob-backed revisions survive index reconstruction.
        with patch.object(TrajectoryStore, 'published_events', side_effect=AssertionError('Insights read the log')):
            result = reads.insights(views, {})
        self.assertEqual([(row.friction_code, row.count) for row in result.friction_codes], [('F7', 2)])
        hotspot, = result.hotspots
        self.assertEqual(hotspot.count, 2)
        self.assertEqual([(link.run_id, link.revision) for link in hotspot.drilldown], [(run_id, revision)])
