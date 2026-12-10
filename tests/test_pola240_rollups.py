"""POLA-240 indexed projections against disposable committed Profile storage."""
import os
import sqlite3
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch

from evolis.contracts.dashboard import HealthInsights, RunPage
from evolis.contracts.dashboard_rollups import DailyInsights, HotspotRuns, RunLitePage
from evolis.core.run_store import RunStore
from evolis.core.trajectory.trajectory import TrajectoryStore
from evolis.core.trajectory.trajectory_stats import BILLABLE, Pricing
from evolis.core.trajectory.v1_store import SQLiteTrajectoryStore
from evolis.core.workflow import CapabilityRegistry
from evolis.ports.trajectory import RunHeader, TrajectoryEvent
from evolis.storage import rollups
from evolis.surfaces.dashboard.dashboard_runs import RunViews
from evolis.surfaces.dashboard_api.read_common import safe_identifier
from evolis.surfaces.dashboard_api.read_insights import insights
from evolis.surfaces.dashboard_api.read_runs import get_run, list_runs, project_indexed_run


class IndexedDashboardTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.addCleanup(rollups.stop_index, self.root)
        for dirname, content in (
            ('workflow', 'schema: evolis.workflow/v1\nid: sample\ntasks: [{id: first, uses: sample, rely: []}]\n'),
            ('task', 'title: Sample\nguide: Example\ntools: []\nacceptance: []\n'),
        ):
            (self.root / dirname).mkdir()
            (self.root / dirname / 'sample.yaml').write_text(content, encoding='utf-8')
        self.views = RunViews(self.root)
        self.store = RunStore(self.root)
        self.trajectory = TrajectoryStore(self.root)

    def create(self, control=None):
        return self.store.create('sample', CapabilityRegistry({}, {}), control=control,
                                 execution_scope={'workflow_config': {'repository': 'org/repo'}})

    def refresh(self, project=project_indexed_run):
        rollups.refresh(self.root, project, safe_identifier)

    def test_cold_read_returns_without_scanning_and_background_converges(self):
        run = self.create()
        entered, release = Event(), Event()

        def slow_project(*args):
            entered.set()
            if not release.wait(3):
                raise RuntimeError('fixture gate timed out')
            return project_indexed_run(*args)

        with patch('evolis.surfaces.dashboard_api.read_runs.project_indexed_run', slow_project):
            try:
                cold = list_runs(self.views, {'view': 'lite'})
                assert isinstance(cold, RunLitePage)
                self.assertFalse(cold.complete)
                self.assertEqual(cold.items, [])
                self.assertTrue(entered.wait(2))
            finally:
                release.set()
            stop = monotonic() + 3
            while monotonic() < stop:
                page = list_runs(self.views, {'view': 'lite'})
                assert isinstance(page, RunLitePage)
                if page.complete:
                    break
                sleep(0.01)
            self.assertTrue(page.complete)
            self.assertEqual([row.run_id for row in page.items], [run['run_id']])

    @unittest.skipUnless(os.name == 'posix', 'requires POSIX Gateway holder verification')
    def test_hot_lite_cursor_filters_turn_lease_and_legacy_shape(self):
        expiry = datetime.now(timezone.utc) + timedelta(minutes=2)
        active = {'binding': {'binding_id': 'binding', 'session_id': 'session', 'session_key': 'key'},
                  'execution_allowed': True, 'stop_revision': 1}
        old = self.create()
        new = self.create(active)
        invalid = self.create(active | {'binding': active['binding'] | {'session_id': 'other-session'}})
        with closing(sqlite3.connect(self.root / 'state.db')) as host, host:
            host.execute('CREATE TABLE session_turn_leases '
                         '(conversation_id TEXT PRIMARY KEY, holder TEXT, expires_at REAL)')
            host.executemany('INSERT INTO session_turn_leases VALUES (?, ?, ?)',
                             [('session', f'gateway:pid={os.getpid()}', expiry.timestamp()),
                              ('other-session', 'unverifiable-holder', expiry.timestamp())])
        self.assertIsInstance(list_runs(self.views, {}), RunPage)
        with patch('evolis.surfaces.dashboard_api.read_runs.indexed'):
            self.refresh()
            lite = {'view': 'lite', 'limit': 1}
            with patch.object(RunStore, 'read', side_effect=AssertionError('request parsed a Run snapshot')):
                for sort in ('active_first', 'created_desc', 'updated_desc', 'waiting_asc'):
                    query = lite | {'sort': sort}
                    page = list_runs(self.views, query)
                    assert isinstance(page, RunLitePage)
                    self.assertTrue(page.complete)
                    self.assertEqual((page.total, page.active), (3, 2))
                    rows = page.items[:]
                    with self.assertRaises(ValueError):
                        list_runs(self.views, query | {'cursor': page.next_cursor, 'workflow_id': 'other'})
                    while page.next_cursor:
                        page = list_runs(self.views, query | {'cursor': page.next_cursor})
                        assert isinstance(page, RunLitePage)
                        rows.extend(page.items)
                    self.assertEqual({row.run_id for row in rows}, {old['run_id'], new['run_id'], invalid['run_id']})
                    self.assertEqual(len(rows), 3)
                    by_id = {row.run_id: row for row in rows}
                    lease = by_id[new['run_id']].turn_lease
                    assert lease is not None
                    self.assertEqual(lease.expires_at, expiry)
                    self.assertIsNone(by_id[invalid['run_id']].turn_lease)
                self.assertEqual(list_runs(self.views, lite | {'status': 'active', 'state': 'P',
                                                              'workflow_id': 'sample'}).total, 2)
                with patch('evolis.surfaces.dashboard_api.read_runs.datetime') as clock:
                    clock.now.return_value = expiry
                    expired = list_runs(self.views, lite | {'limit': 4})
                    assert isinstance(expired, RunLitePage)
                    self.assertTrue(all(row.turn_lease is None for row in expired.items))

    def test_rollups_historical_incremental_utc_cost_and_exact_revision(self):
        run = self.create()
        run_id = run['run_id']
        now = datetime.now(timezone.utc)
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        previous_day = midnight - timedelta(seconds=1)
        date_offset = previous_day.astimezone(timezone(timedelta(hours=5)))
        common = dict(trajectory_id='session', run_id=run_id, model='model', provider='vendor', agent_runtime='hermes')
        self.trajectory.append(track='agent', kind='llm.usage', usage={'input_tokens': 100, 'output_tokens': 0},
                               observed_at=date_offset.isoformat(), **common)
        self.trajectory.append(track='agent', kind='llm.usage', usage={'output_tokens': 2}, **common)
        self.trajectory.append(track='agent', kind='turn.finished', duration_ms=0,
                               usage={'input_tokens': 900}, **common)
        for _ in range(2):
            self.trajectory.append(track='evolis', kind='run.stalled_alert', task='first',
                                   payload={'revision': 0}, **common)
        self.trajectory.append(track='agent', kind='llm.error', outcome='error', **common)
        pricing = Pricing({('vendor', 'model'): {key: int(key == 'input_tokens') * 5 for key in BILLABLE}},
                          usd_to_cny=7)
        with patch('evolis.surfaces.dashboard_api.read_insights.indexed'):
            self.refresh()
            with patch.object(RunStore, 'read', side_effect=AssertionError('unexpected full snapshot read')):
                self.refresh()  # Unchanged source tuple and event anchor are a no-op.
                daily = insights(self.views, {'range': '7d', 'dim': 'model'}, pricing=pricing)
            assert isinstance(daily, DailyInsights)
            self.assertTrue(daily.complete)
            self.assertEqual(daily.totals.runs_started, 1)
            self.assertEqual(daily.totals.usage_samples, 2)
            self.assertEqual((daily.totals.input_tokens, daily.totals.output_tokens), (100, 2))
            self.assertIsNone(daily.totals.reasoning_tokens)
            self.assertEqual((daily.totals.duration_samples, daily.totals.duration_ms), (1, 0))
            self.assertEqual(daily.totals.cost_samples, 1)
            assert daily.totals.cost_usd is not None
            self.assertAlmostEqual(daily.totals.cost_usd, 0.0005)
            assert daily.totals.cost_cny is not None
            self.assertAlmostEqual(daily.totals.cost_cny, 0.0035)
            codes = dict.fromkeys(('F1', 'F2', 'F3', 'F4', 'F5', 'F6'), 0) | {'F7': 2}
            self.assertEqual(daily.totals.friction_codes, codes)
            self.assertEqual(daily.totals.error_classes['idle_spin'], 2)
            self.assertEqual(daily.totals.errors, 3)
            before = next(row for row in daily.days if row.day == previous_day.date())
            self.assertEqual((before.workflow, before.key, before.metrics.output_tokens), ('sample', 'model', 0))
            self.assertIsNotNone(before.evolis_version)
            self.assertEqual(before.evolis_version, self.store.read(run_id)['evolis_version'])
            filtered = insights(self.views, {'dim': 'model', 'workflow_id': 'sample',
                                             'evolis_version': before.evolis_version})
            assert isinstance(filtered, DailyInsights)
            self.assertEqual(filtered.totals.input_tokens, 100)
            excluded = insights(self.views, {'dim': 'model', 'workflow_id': 'missing'})
            assert isinstance(excluded, DailyInsights)
            self.assertEqual(excluded.days, [])
            self.assertEqual(excluded.totals.runs_started, 0)
            hot = daily.hotspots[0]
            self.assertEqual(hot.count, 2)
            query = {'view': 'hotspot', 'workflow_id': hot.workflow, 'subtype': hot.subtype,
                     'repository': hot.repository, 'task': hot.task}
            drill = insights(self.views, query)
            assert isinstance(drill, HotspotRuns)
            self.assertEqual([(ref.run_id, ref.revision) for ref in drill.items], [(run_id, 0)])
            self.assertEqual(get_run(self.views, run_id, {'revision': 0}).revision, 0)
            self.store.commit(run_id, expected_revision=0, task_states={'first': 'S'},
                              decision={'kind': 'checkout', 'task_name': 'first', 'action': 'success',
                                        'from': 'P', 'to': 'S', 'observed_at': now.isoformat()})
            self.trajectory.append(track='agent', kind='llm.usage', usage={'input_tokens': 7},
                                   observed_at=date_offset.isoformat(), **common)
            self.refresh()
            self.refresh()
            drill_after = insights(self.views, query)
            assert isinstance(drill_after, HotspotRuns)
            self.assertEqual(drill_after.items, [])
            after = insights(self.views, {'view': 'rollups'}, pricing=pricing)
            assert isinstance(after, DailyInsights)
            self.assertEqual(after.totals.input_tokens, 107)
            self.assertEqual(after.totals.runs_completed, 1)
            self.assertEqual(after.totals.friction_codes['F7'], 2)
            self.assertIsInstance(insights(self.views, {'since': previous_day, 'until': now}), HealthInsights)

    def test_reads_durable_v1_observed_cost_tokens_and_wait_time(self):
        run_id = self.create()['run_id']
        store = SQLiteTrajectoryStore.for_profile(self.root)
        store.write_header(RunHeader.model_validate({
            'schema': 'evolis.trajectory_run_header/v1', 'run_id': run_id, 'repository': 'org/repo', 'sha': 'a' * 40,
            'experiment_vector': {'asset_refs': {}, 'fingerprints': {}, 'runtime': 'hermes', 'tier': 1,
                                  'baseline': {'primary': 'a' * 40}},
            'work_snapshot': {'repositories': {'primary': {'head_sha': 'a' * 40}}},
        }))
        row = dict(schema='evolis.trajectory_event/v1', run_id=run_id, ts=datetime.now(timezone.utc),
                   host_runtime='hermes', model_id='daemon', account_label='not-exposed')
        store.append_event(TrajectoryEvent.model_validate(row | {'event_type': 'friction_detected',
                                                                  'friction_code': 'F2', 'error_class': 'timeout'}))
        store.append_event(TrajectoryEvent.model_validate(row | {'event_type': 'human_wait_span', 'duration_ms': 700}))
        store.append_event(TrajectoryEvent.model_validate(row | {'event_type': 'llm.usage', 'tokens': {'input': 5},
                                                                  'cost': {'usd': 0.03, 'source': 'observed'}}))
        self.refresh()
        self.refresh()
        with patch('evolis.surfaces.dashboard_api.read_insights.indexed'):
            daily = insights(self.views, {'view': 'rollups', 'dim': 'agent_runtime'})
        assert isinstance(daily, DailyInsights)
        self.assertTrue(daily.complete)
        self.assertEqual(daily.totals.cost_samples, 1)
        self.assertEqual(daily.totals.cost_usd, 0.03)
        self.assertIsNone(daily.totals.cost_cny)
        self.assertEqual(daily.totals.input_tokens, 5)
        self.assertEqual(daily.totals.error_classes['timeout'], 1)
        self.assertEqual(daily.totals.friction_codes['F2'], 1)
        self.assertEqual(daily.totals.human_wait_ms, 700)
        self.assertNotIn('not-exposed', daily.model_dump_json())

    def test_background_recovers_historical_log_without_changing_it(self):
        self.create()
        before = self.trajectory.log.read_bytes()
        self.trajectory.index.unlink()
        self.refresh()
        with patch('evolis.surfaces.dashboard_api.read_insights.indexed'):
            daily = insights(self.views, {'range': '7d'})
        assert isinstance(daily, DailyInsights)
        self.assertTrue(daily.complete)
        self.assertEqual(daily.totals.runs_started, 1)
        self.assertEqual(daily.totals.events, 1)
        self.assertEqual(self.trajectory.log.read_bytes(), before)

    def test_rollup_failure_does_not_prevent_canonical_publication(self):
        run = self.create()
        with patch.object(rollups, 'refresh', side_effect=OSError('fixture rollup failure')):
            list_runs(self.views, {'view': 'lite'})
            saved = self.store.commit(run['run_id'], expected_revision=0, task_states={}, decision={'kind': 'note'})
        self.assertEqual(self.store.read(run['run_id'])['revision'], saved['revision'])
        self.assertEqual(saved['revision'], 1)
