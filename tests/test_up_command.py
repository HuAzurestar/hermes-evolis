"""Exercise `evolis up` without using installed hosts or live Profiles."""

import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from http import HTTPStatus
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

from evolis.contracts.rpc import PROTOCOL_VERSION, ProtocolError, ToolProxyResult
from evolis.core.config.profile import OWNER, OWNER_FILE
from evolis.surfaces.cli.cli import main

_ROOT = Path(__file__).resolve().parents[1]
_STATUS = 'evolis.surfaces.daemon.client.LocalRPCClient.call_tool'
_READY = ToolProxyResult(output={'status': 'ready', 'rpc_version': PROTOCOL_VERSION})


@unittest.skipUnless(sys.platform in {'linux', 'darwin'}, 'Unix daemon requires Linux or macOS')
class UpTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='eu-')
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.bin = self.home / 'bin'
        self.bin.mkdir()
        self.profile = self.home / 'p'
        self.env = {'PATH': str(self.bin), 'HOME': str(self.home)}
        self.addCleanup(self._cli, 'daemon', 'stop', '--profile-root', self.profile)
        self.http = build_opener(ProxyHandler({}))

    def _cli(self, *args):
        return subprocess.run([sys.executable, str(_ROOT / 'evolis.py'), *args], env=self.env,
                              text=True, capture_output=True, timeout=25, check=False)

    def _up(self):
        return self._cli('up', '--profile-root', self.profile)

    def _dashboard(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Daemon: running (diagnostics only)', result.stdout)
        [url] = [line.removeprefix('Dashboard: ') for line in result.stdout.splitlines()
                 if line.startswith('Dashboard: ')]
        self.assertRegex(url, r'^http://127\.0\.0\.1:[1-9]\d*/$')
        with self.http.open(url, timeout=3) as response:
            self.assertEqual(response.status, HTTPStatus.OK)
            self.assertIn(b'Evolis', response.read())
        return url

    def _executable(self, name, body='exit 42'):
        path = self.bin / name
        path.write_text(f'#!/bin/sh\n{body}\n', encoding='utf-8')
        path.chmod(0o700)
        return path

    def test_no_hosts_still_starts_dashboard_and_repairs_missing_config(self):
        first = self._up()
        url = self._dashboard(first)
        for section in ('integrations', 'projects'):
            self.assertIn(url + section, first.stderr)
            with self.http.open(url + section, timeout=3) as response:
                self.assertEqual(response.status, HTTPStatus.OK)
        for host in ('Hermes', 'Claude Code', 'Pi'):
            self.assertIn(f'{host}: not found\n', first.stdout)
        self.assertEqual((self.profile / OWNER_FILE).read_bytes(), OWNER)
        config = self.profile / 'config.yaml'
        self.assertEqual(config.read_bytes(), b'{}\n')
        config.unlink()
        self.assertEqual(self._dashboard(self._up()), url)
        self.assertEqual(config.read_bytes(), b'{}\n')
        stopped = self._cli('daemon', 'stop', '--profile-root', self.profile)
        self.assertEqual((stopped.returncode, stopped.stdout), (0, 'stopped\n'), stopped.stderr)
        with self.assertRaises(URLError):
            self.http.open(url, timeout=2)

    def test_hermes_home_and_alternative_hosts_are_discovered_without_copying_default(self):
        hermes_root = self.home / 'h'
        hermes_root.mkdir()
        default = hermes_root / 'config.yaml'
        default.write_bytes(b'model: private-default\n')
        (hermes_root / '.env').write_bytes(b'TOKEN=fixture-not-for-copy\n')
        self.profile = hermes_root / 'profiles' / 'p'
        hermes = self._executable('hermes', 'test "$*" = "--profile default config path" || exit 42\n'
                                           'printf "%s\\n" "$HOME/h/config.yaml"')
        claude = self._executable('claude')
        pi = self._executable('pi')
        # The lifecycle is exercised separately with a short socket path.
        output = StringIO()
        with (patch.dict(os.environ, self.env, clear=True), redirect_stdout(output),
              patch(_STATUS, return_value=_READY) as health,
              patch('evolis.surfaces.daemon.lifecycle.start_dashboard', return_value='http://127.0.0.1:1/') as start):
            self.assertEqual(main(['up', '--profile', 'p']), 0)
        start.assert_called_once_with(self.profile)
        health.assert_called_once()
        request = health.call_args.args[0]
        self.assertEqual((request.name, request.arguments), ('evolis_daemon_status', {}))
        self.assertIsNone(request.context.run_id)
        for host, path in {'Hermes': hermes, 'Claude Code': claude, 'Pi': pi}.items():
            self.assertIn(f'{host}: {path}\n', output.getvalue())
        self.assertEqual((self.profile / 'config.yaml').read_bytes(), b'{}\n')
        self.assertEqual(default.read_bytes(), b'model: private-default\n')
        self.assertFalse((self.profile / '.env').exists())
        self.assertFalse((self.profile / 'plugins').exists())
        self.assertFalse((self.profile / 'workflow').exists())

    def test_standalone_named_profile_uses_evolis_home(self):
        expected = self.home / '.evolis' / 'profiles' / 'offline'
        with (patch.dict(os.environ, {**self.env, 'EVOLIS_PROFILE': 'offline'}, clear=True),
              patch(_STATUS, return_value=_READY),
              patch('evolis.surfaces.daemon.lifecycle.start_dashboard', return_value='http://127.0.0.1:1/') as start):
            self.assertEqual(main(['up']), 0)
        start.assert_called_once_with(expected)
        self.assertEqual((expected / OWNER_FILE).read_bytes(), OWNER)

    def test_never_publishes_untrusted_dashboard_address(self):
        for url in ('https://example.org/', 'http://127.0.0.1:65536/', 'http://127.0.0.1:1/?key=private',
                    'http://127.0.0.1:***@other/', 'http://127.0.0.1:0/'):
            with (self.subTest(url=url), patch('evolis.surfaces.cli.up_command.shutil.which', return_value=None),
                  patch('evolis.surfaces.daemon.lifecycle.start_dashboard', return_value=url),
                  patch(_STATUS) as health, redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err):
                self.assertEqual(main(['up', '--profile-root', str(self.profile)]), 1)
                self.assertNotIn(url, out.getvalue() + err.getvalue())
                health.assert_not_called()

    def test_dashboard_alone_is_not_ready_and_never_stops_an_existing_worker(self):
        replies = [None, {'rpc_version': PROTOCOL_VERSION}, {'status': 'ready', 'rpc_version': True},
                   {'status': 'ready', 'rpc_version': PROTOCOL_VERSION + 1},
                   {'status': 'busy', 'rpc_version': PROTOCOL_VERSION}]
        with (patch('evolis.surfaces.cli.up_command.shutil.which', return_value=None),
              patch('evolis.surfaces.daemon.lifecycle.start_dashboard', return_value='http://127.0.0.1:1/'),
              patch('evolis.surfaces.daemon.lifecycle.stop_daemon') as stop,
              patch(_STATUS, side_effect=[*(ToolProxyResult(output=r) for r in replies), ProtocolError(-32003)])):
            for _ in range(len(replies) + 1):
                with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
                    self.assertEqual(main(['up', '--profile-root', str(self.profile)]), 1)
                    self.assertNotIn('Dashboard:', out.getvalue())
                    self.assertNotIn('Optional setup:', err.getvalue())
                    self.assertIn('Daemon', err.getvalue())
            stop.assert_not_called()

    def test_rejects_redirected_dashboard_settings_before_repair(self):
        self.profile.mkdir(mode=0o700)
        (self.profile / OWNER_FILE).write_bytes(OWNER)
        (self.profile / 'evolis.yaml').symlink_to(self.home / 'other.yaml')
        result = self._up()
        self.assertEqual(result.returncode, 1)
        self.assertIn('owner-controlled file', result.stderr)
        self.assertFalse((self.profile / 'config.yaml').exists())
        self.assertFalse((self.profile / 'evolis').exists())

    def test_reuses_preexisting_rpc_daemon_and_does_not_overwrite_config(self):
        self.profile.mkdir(mode=0o700)
        (self.profile / OWNER_FILE).write_bytes(OWNER)
        config = self.profile / 'config.yaml'
        config.write_bytes(b'model: custom\n')
        started = self._cli('daemon', 'start', '--profile-root', self.profile)
        self.assertEqual((started.returncode, started.stdout), (0, 'running\n'), started.stderr)
        rpc = self.profile / 'evolis' / 'daemon' / 'rpc.sock'
        inode = rpc.stat().st_ino
        with ThreadPoolExecutor(max_workers=2) as pool:
            starts = [pool.submit(self._up) for _ in range(2)]
            first, second = [self._dashboard(start.result()) for start in starts]
        self.assertEqual(first, second)
        self.assertEqual(rpc.stat().st_ino, inode)
        self.assertEqual(config.read_bytes(), b'model: custom\n')

    def test_refuses_unmanaged_root_and_redirected_owned_config(self):
        self.profile.mkdir(mode=0o700)
        result = self._up()
        self.assertEqual(result.returncode, 1)
        self.assertIn('not managed by Evolis', result.stderr)
        self.assertEqual(list(self.profile.iterdir()), [])
        (self.profile / OWNER_FILE).write_bytes(OWNER)
        canary = self.home / 'elsewhere.yaml'
        canary.write_bytes(b'untouched\n')
        (self.profile / 'config.yaml').symlink_to(canary)
        result = self._up()
        self.assertEqual(result.returncode, 1)
        self.assertIn('owner-controlled file', result.stderr)
        self.assertEqual(canary.read_bytes(), b'untouched\n')
        self.assertFalse((self.profile / 'evolis').exists())

    def test_refuses_profile_symlinks_and_deleted_names(self):
        elsewhere = self.home / 'elsewhere'
        elsewhere.mkdir()
        (elsewhere / OWNER_FILE).write_bytes(OWNER)
        self.profile.symlink_to(elsewhere, target_is_directory=True)
        self.assertEqual(self._up().returncode, 1)
        self.assertEqual([entry.name for entry in elsewhere.iterdir()], [OWNER_FILE])
        profiles = self.home / 'profiles'
        deleted = profiles / '.deleted' / 'retired'
        deleted.mkdir(parents=True)
        result = self._cli('up', '--profile-root', profiles / 'retired')
        self.assertEqual(result.returncode, 1)
        self.assertIn('marked deleted', result.stderr)
        self.assertFalse((profiles / 'retired').exists())

    def test_dashboard_failure_does_not_report_url_and_can_be_retried(self):
        self.profile.mkdir(mode=0o700)
        (self.profile / OWNER_FILE).write_bytes(OWNER)
        config = self.profile / 'evolis.yaml'
        config.write_text('dashboard: [broken]\n', encoding='utf-8')
        result = self._up()
        self.assertEqual(result.returncode, 1)
        self.assertIn('Dashboard failed to start', result.stderr)
        self.assertNotIn('Dashboard:', result.stdout)
        status = self._cli('daemon', 'status', '--profile-root', self.profile)
        self.assertEqual((status.returncode, status.stdout), (0, 'running\n'))
        config.unlink()
        self._dashboard(self._up())
