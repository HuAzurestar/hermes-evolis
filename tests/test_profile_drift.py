"""Version-drift advisories through the CLI and loopback Dashboard."""
from http.client import HTTPConnection
import os
from threading import Thread
import unittest
from unittest.mock import patch

from evolis.asset_install import _catalog
from evolis.dashboard import DashboardServer
from evolis.lifecycle import Installation, payload_bytes

import test_named_profiles


class ProfileDriftTests(unittest.TestCase):
    snapshot = staticmethod(test_named_profiles.NamedProfileTests.snapshot)

    def setUp(self):
        self.fixture = test_named_profiles.NamedProfileTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root, self.home, self.name = self.fixture.root, self.fixture.home, self.fixture.name
        self.version = '0.2.6'
        version = patch('evolis.updates.package_version', side_effect=lambda *_: self.version)
        version.start()
        self.addCleanup(version.stop)
        self.target = Installation(self.root, self.fixture.launcher, self.name)
        self.install = f'evolis install --profile {self.name}'

    def test_plugin_warning_compares_the_recorded_payload_version(self):
        def old_payload(name):
            data = payload_bytes(name)
            return data + b'\n# prior payload\n' if name == '__init__.py' else data

        with patch('evolis.lifecycle_payload.payload_bytes', side_effect=old_payload):
            self.command('install')
        entry = self.target.plugin / '__init__.py'
        self.assertNotIn('WARNING: Evolis CLI', self.command('start'))  # Equal versions.
        self.version = '0.2.7.post1+gabc'
        before = self.snapshot(self.home)
        output = self.command('start')
        self.assertIn('WARNING: Evolis CLI 0.2.7.post1+gabc', output)
        self.assertIn('plugin (0.2.6)', output)
        self.assertIn(self.install, output)
        self.assertIn('restart the Hermes session', output)
        self.assertEqual(self.fixture.calls[-1][-1], '--tui')
        self.assertEqual(self.snapshot(self.home), before)
        entry.write_bytes(entry.read_bytes() + b'# manually edited\n')
        self.assertNotIn('WARNING: Evolis CLI', self.command('start'))

    def command(self, command, *flags):
        code, output, _ = self.fixture.invoke(command, self.name, *flags)
        self.assertEqual(code, 0, output)
        return output

    def old_assets(self):
        catalog = _catalog()
        catalog['task']['verify-change'] += b'\n# from an older package\n'
        with patch('evolis.asset_install._catalog', return_value=catalog), \
                patch('evolis.asset_install.version', return_value=self.version):
            self.command('install', '--add-asset', 'verify-only')

    def test_asset_only_warning_keeps_start_and_doctor_read_only(self):
        self.old_assets()
        self.version = '0.2.7'
        before = self.snapshot(self.home)
        for command in ('start', 'doctor'):
            with self.subTest(command=command):
                output = self.command(command)
                self.assertIn('WARNING: Evolis CLI 0.2.7', output)
                self.assertIn('verify-only', output)
                self.assertIn(f'{self.install} --upgrade-asset verify-only', output)
                self.assertIn('restart the Hermes session', output)
        self.assertTrue(any(call[-1] == '--tui' for call in self.fixture.calls))
        self.assertEqual(self.snapshot(self.home), before)
        self.command('install', '--upgrade-asset', 'verify-only')
        self.assertNotIn('WARNING: Evolis CLI', self.command('doctor'))

    def test_dashboard_summary_is_profile_scoped_and_refreshes_after_upgrade(self):
        self.old_assets()
        self.version = '0.2.7'
        with patch.dict(os.environ, {}, clear=True), \
                DashboardServer(0, data_root=self.root, initial_profile=self.name) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                def get(path):
                    client = HTTPConnection('127.0.0.1', server.server_port, timeout=5)
                    try:
                        client.request('GET', path)
                        response = client.getresponse()
                        self.assertEqual(response.status, 200)
                        return response.read().decode('utf-8')
                    finally:
                        client.close()

                before = self.snapshot(self.fixture.homes)
                for path in ('/', f'/p/{self.name}/runs'):
                    self.assertIn(f'{self.install} --upgrade-asset verify-only', get(path))
                self.assertNotIn('--upgrade-asset', get('/p/evolis/platform-preview'))
                self.assertEqual(self.snapshot(self.fixture.homes), before)
                self.command('install', '--upgrade-asset', 'verify-only')
                self.assertNotIn('--upgrade-asset', get('/'))
            finally:
                server.shutdown()
                thread.join()

    def test_assets_skip_equal_newer_locally_edited_and_absent(self):
        self.old_assets()
        self.assertNotIn('WARNING: Evolis CLI', self.command('doctor'))
        self.version = '0.2.5'
        self.assertNotIn('WARNING: Evolis CLI', self.command('doctor'))
        self.version = '0.2.7'
        task = self.home / 'task' / 'verify-change.yaml'
        task.write_bytes(task.read_bytes() + b'# local edit\n')
        self.assertNotIn('WARNING: Evolis CLI', self.command('doctor'))
        task.unlink()
        self.assertNotIn('WARNING: Evolis CLI', self.command('doctor'))
