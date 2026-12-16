"""Exercise first-load Dashboard reads during the real SQLite WAL transition."""
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import patch

import test_dashboard_discovery as discovery

from evolis.contracts.dashboard import RunPage
from evolis.storage import rollups
from evolis.surfaces.dashboard_api.read_common import safe_identifier
from evolis.surfaces.dashboard_api.read_runs import project_indexed_run

BASE = '/api/v1/profiles/evolis/'
RUNS = BASE + 'runs?view=workbench'


class DashboardStartupTests(discovery.DashboardHTTPCase):
    def setUp(self):
        super().setUp()
        self.profile = self.root / 'profiles' / 'evolis'
        self.index = self.profile / 'evolis' / 'dashboard-rollups-v3.sqlite3'
        self.addCleanup(rollups.stop_index, self.profile)

    def test_first_requests_during_wal_transition(self):
        entered, release = Event(), Event()
        connect = sqlite3.connect

        class GatedWriter(sqlite3.Connection):
            def execute(self, sql, *args, **kwargs):
                cursor = super().execute(sql, *args, **kwargs)
                if sql == 'PRAGMA journal_mode=WAL':
                    # Pause after SQLite steps the pragma, before the cursor is consumed.
                    entered.set()
                    if not release.wait(10):
                        raise TimeoutError('WAL transition not released')
                return cursor

        def gated_connect(database, *args, **kwargs):
            if isinstance(database, Path) and database.name == self.index.name:
                kwargs['factory'] = GatedWriter
            return connect(database, *args, **kwargs)

        gate = Barrier(3, timeout=5)

        def first_get(path):
            gate.wait()
            return self.get(path)

        with patch.object(sqlite3, 'connect', gated_connect), ThreadPoolExecutor(max_workers=2) as pool:
            try:
                rollups.indexed(self.profile, project_indexed_run, safe_identifier)
                self.assertTrue(entered.wait(5))
                runs = pool.submit(first_get, RUNS)
                notice = pool.submit(first_get, BASE + 'release-notice')
                connection = self.connection()
                gate.wait()
                connection.request('GET', BASE + 'events')
                with connection.getresponse() as stream:
                    self.assertEqual(stream.status, 200)
                    self.assertEqual(stream.readline(), b': connected\n')
                    self.assertEqual(notice.result(timeout=5)[0], 200)
                    status, _, body = runs.result(timeout=5)
                    self.assertEqual(status, 200)
                    page = RunPage.model_validate_json(body)
                    self.assertFalse(page.complete)
                    self.assertEqual(page.items, [])
            finally:
                release.set()
                rollups.stop_index(self.profile)

        status, _, body = self.get(RUNS)
        self.assertEqual(status, 200)
        page = RunPage.model_validate_json(body)
        self.assertTrue(page.complete)
        self.assertEqual([item.run_id for item in page.items], [self.run_id])

    def test_other_creator_wins_without_losing_its_database(self):
        connect = sqlite3.connect

        def concurrent_create(database, *args, **kwargs):
            if isinstance(database, Path) and database.name == self.index.name and database != self.index:
                # Another process wins the race between the existence check and publication.
                with closing(connect(self.index)) as winner:
                    winner.execute('PRAGMA journal_mode=WAL').fetchone()
                    winner.execute('PRAGMA user_version=42')
            return connect(database, *args, **kwargs)

        with patch.object(sqlite3, 'connect', concurrent_create):
            rollups.refresh(self.profile, project_indexed_run, safe_identifier)
        with rollups.read_index(self.profile) as reader:
            if reader is None:
                self.fail('concurrent creator index not available')
            self.assertEqual(reader.execute('PRAGMA user_version').fetchone()[0], 42)

    def test_corrupt_index_is_not_treated_as_startup(self):
        self.index.write_bytes(b'not a sqlite database')
        self.assertEqual(self.get(RUNS)[0], 503)
        self.assertEqual(self.index.read_bytes(), b'not a sqlite database')
