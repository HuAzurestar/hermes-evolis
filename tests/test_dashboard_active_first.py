"""Default Run ordering through the full, indexed and workbench read paths."""
import json
from datetime import datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlencode

from test_dashboard_discovery import DashboardHTTPCase

from evolis.core.checkout import Checkout
from evolis.core.interaction import begin_interaction
from evolis.core.session_binding import Caller, SessionBinding
from evolis.core.workflow import CapabilityRegistry
from evolis.storage import rollups
from evolis.surfaces.dashboard.dashboard_runs import RunViews
from evolis.surfaces.dashboard_api.read_common import safe_identifier
from evolis.surfaces.dashboard_api.read_runs import list_runs, project_indexed_run
from evolis.workflows.development.builtin_pipeline import APPROVE, DECLINE


class ActiveFirstUnitTests(TestCase):
    def test_missing_update_is_last_in_its_group_and_never_uses_creation_time(self):
        views = RunViews('.', scope='/p/demo', platform_preview=True)
        latest = '2025-01-03T00:00:00Z'
        earlier = '2025-01-01T00:00:00Z'

        def row(name, state, updated):
            return dict(run_id=name * 32, workflow_id='demo', revision=1, current_task='A', state=state,
                        control_state='active', created_at=earlier if updated else latest, updated_at=updated)

        runs = [row('d', 'B', None), row('b', 'P', None), row('c', 'B', latest), row('a', 'P', earlier)]
        with patch.object(views.queries, 'run_list', return_value={'runs': runs}):
            page = list_runs(views, {'limit': 2})
            rest = list_runs(views, {'cursor': page.next_cursor})
            self.assertEqual([item.run_id for item in page.items + rest.items], [name * 32 for name in 'abcd'])
            with self.assertRaises(ValueError):
                list_runs(views, {'sort': 'created_desc', 'cursor': page.next_cursor})


class ActiveFirstTests(DashboardHTTPCase):
    def setUp(self):
        super().setUp()
        self.profile = self.root / 'profiles' / 'evolis'
        self.binding = SessionBinding(self.profile)
        self.store = self.binding.store
        self.registry = CapabilityRegistry({}, {})
        self.addCleanup(rollups.stop_index, self.profile)
        self.stamp(self.run_id, 0, 40)
        # Refresh synchronously so all requests see the same committed index.
        worker = patch('evolis.surfaces.dashboard_api.read_runs.indexed')
        worker.start()
        self.addCleanup(worker.stop)

    def refresh(self):
        rollups.refresh(self.profile, project_indexed_run, safe_identifier)

    def stamp(self, run_id, created, updated, *, deadline=None):
        path = self.profile / 'evolis' / 'runs' / run_id / 'run.json'
        snapshot = self.store.read(run_id)
        epoch = datetime(2025, 1, 1, tzinfo=timezone.utc)
        snapshot['created_at'] = (epoch + timedelta(minutes=created)).isoformat()
        snapshot['updated_at'] = (epoch + timedelta(minutes=updated)).isoformat()
        if deadline is not None:
            # Model an approval receipt in the disposable snapshot, without a delivery operation.
            wait = snapshot['decisions'][-1]
            wait['development_approval_call'] = 'offer'
            wait['interaction_spec']['questions'][0]['choices'] = [APPROVE, DECLINE]
            receipt = {key: wait[key] for key in ('claim_id', 'binding_id', 'task_name')}
            receipt.update(kind='task_tool_finished', call_id='offer',
                           result={'head_sha': 'a' * 40, 'authorization': {'expires': deadline.timestamp()}})
            snapshot['decisions'].insert(-1, receipt)
            snapshot['revision'] += 1
        path.write_text(json.dumps(snapshot), encoding='utf-8')
        return run_id

    def blocked(self, name, updated, *, restricted=False, deadline=None):
        actor = Caller(name, 'route-' + name)
        run_id = self.binding.run(actor, {'workflow_name': 'demo'}, self.registry)['run_id']
        Checkout(self.binding, {}).submit(actor, 'A', 'claim')
        snapshot = self.store.read(run_id)
        spec = {'mode': 'env_secret', 'env_vars': [{'name': 'DEMO_KEY'}]} if restricted else {
            'mode': 'question', 'questions': [{'kind': 'single_select', 'question': 'Continue?',
                                              'choices': ['Yes', 'No']}]}
        begin_interaction(self.store, run_id, expected_revision=snapshot['revision'], task_name='A',
                          claim_id=snapshot['control']['claims']['A']['claim_id'], turn_id='turn',
                          call_id='wait', reason='Confirm', **spec)
        return self.stamp(run_id, 1, updated, deadline=deadline)

    def test_cached_approval_expires_without_reindex_and_preview_never_prioritizes_it(self):
        deadline = datetime.now(timezone.utc) + timedelta(hours=1)
        approval = self.blocked('approval', 45, deadline=deadline)
        restricted = self.blocked('restricted', 50, restricted=True)
        self.refresh()
        views = RunViews(self.profile, profile='evolis')
        preview = RunViews(self.profile, scope='/p/evolis', platform_preview=True)
        self.assertEqual(list_runs(preview, {'view': 'lite'}).answerable_count, 0)
        for params in ({}, {'view': 'lite'}, {'view': 'workbench'}):
            with self.subTest(params=params):
                current = list_runs(views, params).items
                self.assertEqual([row.run_id for row in current], [approval, self.run_id, restricted])
                self.assertTrue(current[0].answerable)
                hidden = list_runs(preview, params).items
                self.assertEqual([row.run_id for row in hidden], [self.run_id, restricted, approval])
                self.assertFalse(any(row.answerable for row in hidden))
                with (
                    patch('evolis.surfaces.dashboard_api.read_runs.datetime', wraps=datetime) as clock,
                    patch('evolis.surfaces.dashboard.dashboard_clarify.time.time', return_value=deadline.timestamp()),
                ):
                    clock.now.return_value = deadline
                    expired = list_runs(views, params).items
                    self.assertEqual(list_runs(views, {'view': 'lite'}).answerable_count, 0)
                self.assertEqual([row.run_id for row in expired], [self.run_id, restricted, approval])
                self.assertFalse(any(row.answerable for row in expired))

    def page(self, **params):
        status, _, body = self.get('/api/v1/profiles/evolis/runs?' + urlencode(params))
        self.assertEqual(status, 200)
        return json.loads(body)

    def test_http_first_25_and_continuations_share_rank_time_and_id(self):
        recent = self.blocked('recent', 45)
        older = self.blocked('older', 35)
        restricted = self.blocked('restricted', 55, restricted=True)
        # A tie spans the first-page boundary. Newer creation must not bury old, recently updated blocks.
        tied = [self.stamp(self.store.create('demo', self.registry)['run_id'], n, 32) for n in range(2, 28)]
        self.refresh()
        lite = self.page(view='lite', limit=1)
        self.assertEqual((lite['awaiting_human'], lite['answerable_count']), (3, 2))
        expected = [recent, self.run_id, older, restricted, *sorted(tied)]
        for params in ({}, {'view': 'lite'}, {'view': 'workbench'}):
            with self.subTest(params=params):
                first = self.page(**params, limit=25)
                self.assertEqual((first['total'], first['active'], first['awaiting_human']), (len(expected), 1, 3))
                self.assertEqual([row['run_id'] for row in first['items']], expected[:25])
                self.assertEqual([row['run_id'] for row in first['items'] if row['answerable']], [recent, older])
                rest = self.page(**params, sort='active_first', limit=25, cursor=first['next_cursor'])
                self.assertEqual([row['run_id'] for row in rest['items']], expected[25:])
                self.assertIsNone(rest['next_cursor'])
                top = self.page(**params, limit=3)
                after = self.page(**params, cursor=top['next_cursor'], limit=1)
                self.assertEqual(after['items'][0]['run_id'], restricted)
                blocks = self.page(**params, state='B', limit=3)
                self.assertEqual([row['run_id'] for row in blocks['items']], [recent, older, restricted])
                for sort, leader in [('updated_desc', restricted), ('created_desc', tied[-1]), ('waiting_asc', recent)]:
                    self.assertEqual(self.page(**params, sort=sort, limit=1)['items'][0]['run_id'], leader)
