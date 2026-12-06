"""Exercise all named-Profile modes at the actual Evolis CLI entry point."""
import contextlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from evolis.cli import main
from evolis.lifecycle import OWNER


class NamedProfileTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.homes = self.root / 'profiles'
        self.homes.mkdir()
        self.production = self.homes / 'evolis'
        self.production.mkdir()
        (self.production / '.evolis-install.json').write_bytes(OWNER)
        (self.production / 'config.yaml').write_bytes(b'model: production\n')
        self.name = 'evolis-test'
        self.home = self.homes / self.name
        self.launcher = self.root / 'hermes'
        self.calls = []
        self.env = {'HERMES_PYTHON': ''}

    def host(self, command, **kwargs):
        self.calls.append(command)
        if command[-1] == '--help':
            return subprocess.CompletedProcess(command, 0, stdout=b'--no-credentials')
        if 'create' in command:
            i = command.index('create')
            self.assertEqual(command[i - 3:i], ['--profile', 'default', 'profile'])
            name = command[i + 1]
            home = Path(kwargs['env']['HERMES_HOME']) / 'profiles' / name
            home.mkdir(parents=True)
            (home / 'config.yaml').write_bytes(b'model: test\n')
            return subprocess.CompletedProcess(command, 0)
        profile = command[command.index('--profile') + 1] if '--profile' in command else 'default'
        if command[-2:] == ['config', 'path']:
            home = self.root if profile == 'default' else self.homes / profile
            return subprocess.CompletedProcess(command, 0 if home.is_dir() else 1,
                                               stdout=str(home / 'config.yaml'))
        if command[-4:] == ['config', 'get', 'model', '--json']:
            return subprocess.CompletedProcess(command, 0, stdout='"test"')
        if command[-1] == '--tui':
            return subprocess.CompletedProcess(command, 0)
        raise AssertionError(command)

    def invoke(self, command, name=None, *flags):
        out = io.StringIO()
        with patch.dict(os.environ, self.env, clear=True), patch('evolis.cli.shutil.which', return_value=str(self.launcher)), \
                patch('evolis.hermes_runtime.discover_runtime', return_value=(self.root, Path(sys.executable))), \
                patch('evolis.cli.subprocess.run', side_effect=self.host), \
                patch('evolis.cli.serve') as serve, contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                code = main([command, *(['--profile', name] if name is not None else []), *flags])
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), serve.call_args

    @staticmethod
    def snapshot(root):
        return {path.relative_to(root): path.read_bytes() for path in root.rglob('*') if path.is_file()}

    def test_named_lifecycle_and_views_leave_production_unchanged(self):
        production = self.snapshot(self.production)
        code, output, _ = self.invoke('install', self.name)
        self.assertEqual(code, 0, output)
        self.assertIn(str(self.home), output)
        self.assertEqual((self.home / '.evolis-install.json').read_bytes(), OWNER)
        self.assertTrue((self.home / 'plugins' / 'evolis' / 'plugin.yaml').is_file())
        self.assertFalse((self.home / 'plugins' / self.name).exists())
        code, output, _ = self.invoke('doctor', self.name)
        self.assertEqual(code, 0, output)
        self.assertIn(str(self.home), output)
        self.assertEqual(self.invoke('start', self.name)[0], 0)
        self.assertEqual(self.calls[-1], [str(self.launcher), '--profile', self.name, '--tui'])
        code, output, served = self.invoke('dashboard', self.name, '--port', '0')
        self.assertEqual(code, 0, output)
        self.assertEqual(served.args, (0,))
        self.assertEqual(served.kwargs, {'data_root': self.root, 'initial_profile': 'default'})
        retained = self.home / 'evolis' / 'runs' / 'retained.json'
        retained.write_bytes(b'{"evidence":true}\n')
        code, output, _ = self.invoke('uninstall', self.name)
        self.assertEqual(code, 0, output)
        self.assertFalse((self.home / 'plugins' / 'evolis' / 'plugin.yaml').exists())
        self.assertEqual(retained.read_bytes(), b'{"evidence":true}\n')
        self.assertEqual(self.invoke('doctor', self.name)[0], 1)
        self.assertEqual(self.invoke('dashboard', self.name)[2].kwargs['data_root'], self.root)
        self.assertEqual(self.snapshot(self.production), production)
        self.assertEqual(self.invoke('install', self.name)[0], 0)
        self.assertEqual(retained.read_bytes(), b'{"evidence":true}\n')

    def test_cli_fixture_ignores_ambient_settings_but_allows_explicit_opt_in(self):
        with patch.dict(os.environ, {'EVOLIS_SECRET_ALLOW_KEYFILE': '1',
                                     'HERMES_TUI_DIR': str(self.root / 'missing-ui')}):
            self.assertEqual(self.invoke('install', self.name)[0], 0)
            self.assertEqual(self.invoke('start', self.name)[0], 0)
            self.assertNotIn('local secret keyfile mode', self.invoke('doctor', self.name)[1])
            self.env['EVOLIS_SECRET_ALLOW_KEYFILE'] = '1'
            code, output, _ = self.invoke('doctor', self.name)
            self.assertEqual(code, 0, output)
            self.assertIn('local secret keyfile mode', output)
            self.assertEqual(os.environ['HERMES_TUI_DIR'], str(self.root / 'missing-ui'))

    def test_existing_unmarked_profile_is_not_adopted_or_launched(self):
        self.home.mkdir()
        original = self.snapshot(self.homes)
        for command in ('install', 'doctor', 'uninstall', 'start'):
            with self.subTest(command=command):
                code, output, served = self.invoke(command, self.name)
                self.assertNotEqual(code, 0, output)
                self.assertIn('not managed by Evolis', output)
                self.assertIsNone(served)
        self.assertFalse(any(command[-1] == '--tui' for command in self.calls))
        self.assertEqual(self.snapshot(self.homes), original)
        self.assertEqual(self.invoke('dashboard', None, '--profile-root', str(self.home))[2].args,
                         (None, self.home))

    def test_default_and_unsafe_names_are_rejected_before_host_lookup(self):
        for name in ('default', '../evolis', 'Evolis-Test', '..', ''):
            for command in ('install', 'doctor', 'uninstall', 'start'):
                with self.subTest(command=command, name=name):
                    self.assertNotEqual(self.invoke(command, name)[0], 0)
        self.assertEqual(self.calls, [])

    def test_start_rejects_a_misdirected_host_lookup(self):
        self.home.mkdir()
        (self.home / 'config.yaml').touch()
        (self.home / '.evolis-install.json').write_bytes(OWNER)
        with patch.object(self, 'host', return_value=subprocess.CompletedProcess(
                [], 0, stdout=str(self.production / 'config.yaml'))) as lookup:
            code, output, served = self.invoke('start', self.name)
            self.assertEqual(code, 2, output)
            self.assertIn('expected path', output)
            self.assertIsNone(served)
            self.assertEqual(lookup.call_count, 1)
