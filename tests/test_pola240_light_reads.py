"""Cold persisted disclosure, byte limits, and selective daily reads."""
import json
import os
import sqlite3
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from starlette.responses import JSONResponse
from test_pola240_disclosure import _RUN, _SESSION, _TASK, _attach, _checkout, _committed

from evolis.contracts.dashboard_disclosure import MAX_MILESTONE_BYTES, MAX_PREVIEW_BYTES, BlobRef
from evolis.contracts.dashboard_rollups import DailyInsights
from evolis.core.query import QueryNotFound
from evolis.core.run_store import RunStore
from evolis.storage import rollups
from evolis.storage.blob_store import ProfileBlobStore
from evolis.surfaces.dashboard.dashboard_runs import RunViews
from evolis.surfaces.dashboard_api.read_common import safe_identifier
from evolis.surfaces.dashboard_api.read_disclosure import get_blob_preview, get_run_summary
from evolis.surfaces.dashboard_api.read_insights import insights
from evolis.surfaces.dashboard_api.read_runs import project_indexed_run


class LightReads(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.views = RunViews(self.root, profile='default')
        self.index = self.root / 'evolis' / 'dashboard-rollups-v3.sqlite3'
        self.path = _committed(self.root, _RUN, decisions=[_checkout(0)], control={'binding': {
            'session_id': _SESSION, 'session_key': 'agent:default:local:private-route',
        }})

    def refresh(self):
        rollups.refresh(self.root, project_indexed_run, safe_identifier)

    def test_single_parse_then_no_snapshot_for_cold_summary_or_preview(self):
        expected = get_run_summary(self.views, _RUN, {})
        self.assertIsNotNone(expected.session)
        with patch.object(RunStore, 'read', autospec=True, side_effect=RunStore.read) as read:
            self.refresh()
            self.refresh()
            self.assertEqual(read.call_count, 1)
        with rollups.read_index(self.root) as db:
            assert db is not None
            raw = db.execute('SELECT projection FROM run_disclosure').fetchone()[0]
            for hidden in ('private-route', 'excluded-', 'resume_command', 'session_url', 'approval'):
                self.assertNotIn(hidden, raw)
        fresh = RunViews(self.root, profile='default')
        with patch.object(RunStore, 'read', side_effect=AssertionError('snapshot read')):
            self.assertEqual(get_run_summary(fresh, _RUN, {}), expected)
            other = RunViews(self.root, profile='other')
            self.assertIsNone(get_run_summary(other, _RUN, {}).session)
            digest = _attach(self.root, _RUN, b'updated after indexing')
            with patch.object(ProfileBlobStore, 'open_original', side_effect=AssertionError('original opened')):
                self.assertEqual(get_run_summary(fresh, _RUN, {}).blobs[0].blob_id, digest)
                self.assertFalse(get_blob_preview(fresh, _RUN, {'blob_id': digest}).available)
                preview = RunViews(self.root, platform_preview=True)
                summary = get_run_summary(preview, _RUN, {})
                self.assertEqual((summary.blobs, summary.session, summary.approval), ([], None, None))
                with self.assertRaises(QueryNotFound):
                    get_blob_preview(preview, _RUN, {'blob_id': digest})

    def test_replacement_at_same_revision_deletion_and_blocked_approval(self):
        self.refresh()
        stamp = self.path.stat()
        replacement = _committed(self.root, '2' * 32, decisions=[_checkout(1)])
        data = json.loads(replacement.read_bytes())
        data['run_id'] = _RUN
        replacement.write_text(json.dumps(data), encoding='utf-8')
        os.utime(replacement, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        replacement.replace(self.path)
        summary = get_run_summary(self.views, _RUN, {})
        self.assertEqual(summary.checkout_steps[0].stage, 'attempt')
        self.assertIsNone(summary.session)
        facts = dict(task_name=_TASK, binding_id='binding', claim_id='claim')
        candidate = dict(kind='task_tool_finished', call_id='offer', result={'head_sha': 'a' * 40,
                         'authorization': {'expires': 100}}, **facts)
        wait = dict(kind='interaction_wait', to='B', development_approval_call='offer', **facts)
        control = dict(binding={'binding_id': 'binding'}, execution_allowed=True, claims={_TASK: facts})
        _committed(self.root, _RUN, decisions=[candidate, wait], control=control, state='B')
        self.refresh()
        for now, expected in ((99, 'pending'), (100, 'expired')):
            with patch('time.time', return_value=now):
                approval = get_run_summary(self.views, _RUN, {}).approval
                assert approval is not None
                self.assertEqual(approval.status, expected)
        self.path.unlink()
        with self.assertRaises(QueryNotFound):
            get_run_summary(self.views, _RUN, {})
        self.refresh()
        with rollups.read_index(self.root) as db:
            assert db is not None
            self.assertEqual(db.execute('SELECT COUNT(*) FROM run_disclosure').fetchone()[0], 0)

    def test_pre_upgrade_and_broken_projection_fall_back_without_get_repair(self):
        data = json.loads(self.path.read_bytes())
        data['created_at'] = '2026-01-01T00:00:00+00:00'
        self.path.write_text(json.dumps(data), encoding='utf-8')
        expected = get_run_summary(self.views, _RUN, {})
        self.refresh()
        with closing(sqlite3.connect(self.index)) as db, db:
            db.execute('DROP TABLE run_disclosure')
            self.assertEqual(get_run_summary(self.views, _RUN, {}), expected)
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='run_disclosure'").fetchone())
        self.refresh()
        with closing(sqlite3.connect(self.index)) as db, db:
            self.assertEqual(db.execute("SELECT amount FROM daily_rollups WHERE metric='runs_started' "
                                        "AND dimension='workflow'").fetchone(), (1,))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM run_disclosure').fetchone(), (1,))
            db.execute("UPDATE run_disclosure SET projection='bad'")
        self.assertEqual(get_run_summary(self.views, _RUN, {}), expected)

    def test_short_or_growing_sidecar_is_not_a_preview(self):
        digest = _attach(self.root, _RUN, b'1' * 1024)
        sidecar = self.root / 'evolis' / 'blob-previews' / digest[:2] / digest
        sidecar.parent.mkdir(parents=True)
        read = os.read

        def grow(fd, size):
            with sidecar.open('ab') as file:
                file.write(b'+')
            return read(fd, size)

        for action in (lambda fd, size: read(fd, size - 1), grow):
            sidecar.write_bytes(b'a' * MAX_PREVIEW_BYTES)
            with patch('os.read', side_effect=action):
                result = get_blob_preview(self.views, _RUN, {'blob_id': digest})
                self.assertFalse(result.available)
                self.assertIsNone(result.preview_head)
        sidecar.write_bytes(b'x' * (MAX_PREVIEW_BYTES - 1) + bytes([0xc3]))
        self.assertFalse(get_blob_preview(self.views, _RUN, {'blob_id': digest}).available)

    def test_escaped_heads_respect_wire_budget_and_keep_prefix_order(self):
        heads = [f'{i:064x}' for i in range(16)]
        refs = [BlobRef(blob_id=key, uri=f'local://{key}', byte_size=700_000_000, truncated=True,
                        mime='application/octet-stream', preview_head='"' * MAX_PREVIEW_BYTES) for key in heads]
        with patch.object(ProfileBlobStore, 'refs', return_value=(refs, False)):
            summary = get_run_summary(self.views, _RUN, {})
        self.assertLessEqual(len(JSONResponse(summary.model_dump(mode='json')).body), MAX_MILESTONE_BYTES)
        self.assertTrue(summary.blobs_truncated)
        self.assertGreater(len(summary.blobs), 0)
        self.assertEqual(summary.blobs, refs[:len(summary.blobs)])

    def test_workflow_seek_skips_unrelated_cohorts_and_preserves_utc_bounds(self):
        self.refresh()
        start = datetime(2024, 2, 29, tzinfo=timezone.utc)
        params = dict(window='90d', since=start, until=start + timedelta(days=90), workflow_id='wanted',
                      evolis_version='v1', dim='model')
        with closing(sqlite3.connect(self.index)) as db, db:
            rows = [('2024-02-29', f'other{i}', 'v1', 'model', 'key', 'events', 1) for i in range(5000)]
            for day in (-1, 0, 89, 90):
                date = (start + timedelta(days=day)).date().isoformat()
                for version in ('v1', 'v2'):
                    rows.append((date, 'wanted', version, 'model', 'key', 'events', 3))
                    rows.append((date, 'wanted', version, 'workflow', 'wanted', 'runs_started', 1))
            db.executemany('INSERT INTO daily_rollups VALUES (?, ?, ?, ?, ?, ?, ?)', rows)
        with rollups.read_index(self.root) as db:
            assert db is not None
            ticks = []
            db.set_progress_handler(lambda: ticks.append(1), 1000)
            with patch('evolis.surfaces.dashboard_api.read_insights.read_index', return_value=db), \
                    patch('evolis.surfaces.dashboard_api.read_insights.indexed'), \
                    patch.object(RunStore, 'read', side_effect=AssertionError('full scan')):
                report = insights(self.views, params)
            assert isinstance(report, DailyInsights)
            self.assertLess(len(ticks), 20)  # VM instruction budget, not a wall-clock threshold.
            self.assertEqual((report.totals.events, report.totals.runs_started), (6, 2))
            self.assertEqual([bucket.day for bucket in report.days],
                             [start.date(), (start + timedelta(days=89)).date()])
