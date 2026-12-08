"""Profile discovery and cached release notice on the combined listener."""

from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep
from unittest import TestCase
from unittest.mock import patch

import test_dashboard_react as fixtures

from evolis.adapters.hermes import updates
from evolis.contracts.dashboard import ProfileList
from evolis.contracts.dashboard_updates import ReleaseNotice
from evolis.surfaces.dashboard.dashboard import DashboardServer
from evolis.surfaces.dashboard_api import release_notice
from evolis.surfaces.dashboard_api.transport import run_dashboard

RUNNING_VERSION = '0.4.0'
RELEASES = {channel: updates.Release(tag, 'a' * 40) for channel, tag in
            (('stable', '0.4'), ('preview', '0.4.1'), ('test', '0.4.1.20261208000000.abc'))}


class DashboardHTTPCase(TestCase):
    enter_tempdir = fixtures.DashboardReactTests.enter_tempdir
    root: Path
    run_id: str
    bundle: Path

    def setUp(self):
        # Reuse the disposable Profile setup, but start the real FastAPI transport.
        fixtures.DashboardReactTests.setUp(self)

    def start(self, server):
        self.addCleanup(server.server_close)
        thread = Thread(target=run_dashboard, args=(server,), daemon=True)
        thread.start()
        self.addCleanup(self.stop, server, thread)
        self.server = server
        deadline = monotonic() + 8
        while monotonic() < deadline and thread.is_alive():
            try:
                if self.get('/openapi.json')[0] == 200:
                    return server
            except OSError:
                sleep(.025)
        self.fail('FastAPI Dashboard did not start')

    def stop(self, server, thread):
        if thread.is_alive():
            server.update_check.shutdown()
            thread.join(8)
        self.assertFalse(thread.is_alive())

    def connection(self):
        connection = HTTPConnection(server_host := self.server.server_address[0], self.server.server_port, timeout=5)
        self.assertEqual(server_host, '127.0.0.1')
        self.addCleanup(connection.close)
        return connection

    def get(self, path, headers=None):
        connection = self.connection()
        try:
            connection.request('GET', path, headers=headers or {})
            reply = connection.getresponse()
            return reply.status, reply.headers, reply.read()
        finally:
            connection.close()


class DashboardDiscoveryTests(DashboardHTTPCase):
    def test_profiles_indexes_only_discoverable_names_and_uses_read_boundary(self):
        path = '/api/v1/profiles'
        code, _, body = self.get(path + '?current=evolis')
        self.assertEqual(code, 200)
        self.assertEqual(ProfileList.model_validate_json(body).model_dump(), {
            'profiles': ['default', 'evolis'], 'default_profile': 'default', 'current_profile': 'evolis',
        })
        self.assertEqual(self.get(path + '?current=missing')[0], 404)
        self.assertEqual(self.get(path + '?current=default&current=evolis')[0], 400)
        self.assertEqual(self.get(path, {'Origin': 'https://other.example.test'})[0], 403)

    def read_release_notice(self):
        status, _, data = self.get('/api/v1/profiles/evolis/release-notice')
        self.assertEqual(status, 200)
        return ReleaseNotice.model_validate_json(data)

    def settled_release_notice(self):
        deadline = monotonic() + 5
        while monotonic() < deadline:
            notice = self.read_release_notice()
            if not notice.checking:
                return notice
            sleep(.025)
        self.fail('Release check did not finish')

    def test_release_notice_is_single_flight_cached_and_isolated_from_reads(self):
        started, complete = Event(), Event()

        def resolve():
            started.set()
            if not complete.wait(8):
                raise updates.UpdateError('Fixture did not release the lookup')
            return RELEASES

        with (patch.object(release_notice, 'monotonic', return_value=monotonic()) as clock,
              patch.object(updates, 'check_releases', side_effect=resolve) as lookup):
            self.start(DashboardServer(0, data_root=self.root, running_version=RUNNING_VERSION))
            path = '/api/v1/profiles/evolis/release-notice'
            with closing(self.connection()) as conn:
                conn.request('POST', path)
                self.assertEqual(conn.getresponse().status, 405)
            self.assertEqual(self.get(path + '?check=1')[0], 400)
            self.assertEqual(self.get(path.replace('/evolis/', '/missing/'))[0], 404)
            lookup.assert_not_called()
            self.assertTrue(self.read_release_notice().checking)
            try:
                self.assertTrue(started.wait(5))
                self.assertEqual(self.get('/api/v1/profiles/evolis/runs')[0], 200)
                self.assertTrue(self.read_release_notice().checking)
                lookup.assert_called_once_with()
            finally:
                complete.set()
            self.assertEqual(self.settled_release_notice().model_dump(), {
                'current_version': RUNNING_VERSION, 'checking': False,
                'update': {'channel': 'preview', 'version': '0.4.1'},
            })
            lookup.assert_called_once_with()

            lookup.side_effect = updates.UpdateError('private diagnostic')
            clock.return_value += 900
            self.assertTrue(self.read_release_notice().checking)
            self.assertIsNone(self.settled_release_notice().update)
            self.assertEqual(lookup.call_count, 2)
            self.assertEqual(self.get('/api/v1/profiles/evolis/runs')[0], 200)

            lookup.side_effect = None
            lookup.return_value = {'stable': RELEASES['stable'], 'test': RELEASES['test']}
            clock.return_value += 900
            self.assertTrue(self.read_release_notice().checking)
            self.assertIsNone(self.settled_release_notice().update)
            self.assertEqual(lookup.call_count, 3)
