import contextlib
from subprocess import CalledProcessError, CompletedProcess, run
import io
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from evolis.lifecycle import (FILES, Installation, LEGACY_PAYLOAD, LifecycleError, OWNER, PAYLOAD,
                              POLA99_UPGRADE_PAYLOAD, lifecycle, payload_bytes, payload_state)


class LifecycleTests(unittest.TestCase):
    def test_pola99_release_digests_are_recognized_only_for_their_path(self):
        for name, digests in POLA99_UPGRADE_PAYLOAD.items():
            self.assertIn(name, FILES)
            for digest in digests:
                with self.subTest(name=name, digest=digest), patch('evolis.lifecycle.sha256') as sha:
                    sha.return_value.hexdigest.return_value = digest
                    self.assertEqual(payload_state(name, b'old fixture', payload_bytes(name)), 'legacy')
                    self.assertEqual(payload_state('unmanaged.py', b'old fixture', b'new fixture'), 'foreign')
            self.assertEqual(payload_state(name, payload_bytes(name) + b'\n# edited locally\n',
                                           payload_bytes(name)), 'foreign')

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.target = Installation(self.root, Path(sys.executable))

    def invoke(self, command):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = lifecycle(command, self.target)
        return code, stdout.getvalue()

    def managed(self):
        self.target.home.mkdir(parents=True)
        self.target.marker.write_bytes(OWNER)
        self.target.config.write_text(
            '# Keep this comment\nmodel: test\nplugins:\n  enabled: [other]\n'
            '  entries:\n    other: {key: value}\n', encoding='utf-8',
        )

    def test_installed_payload_handles_local_wake_with_fallback_disabled(self):
        self.managed()
        self.assertEqual(self.invoke('install')[0], 0)
        script = """
import os
from pathlib import Path
import sys
plugin = Path(sys.argv[1])
sys.path.insert(0, str(plugin.parent))
from evolis import external_await
assert Path(external_await.__file__).parent == plugin
os.environ.pop('EVOLIS_ALLOW_LOCAL_CLI_WAKE', None)
assert external_await._resume_local(plugin.parent, '', '') == {
    'status': 'disabled', 'reason': 'disabled',
}
"""
        probe = run([sys.executable, '-I', '-c', script, str(self.target.plugin)],
                    cwd=self.root, capture_output=True, text=True, timeout=15)
        self.assertEqual(probe.returncode, 0, probe.stderr)

    def test_install_repair_uninstall_and_preservation(self):
        self.managed()
        ordinary = self.root / 'profiles' / 'ordinary'
        ordinary.mkdir()
        ordinary_config = ordinary / 'config.yaml'
        ordinary_config.write_bytes(b'ordinary: true\n')
        self.assertEqual(self.invoke('install')[0], 0)
        run = self.target.home / 'evolis' / 'runs' / 'run.json'
        run.write_bytes(b'{"seq":1}\n')
        before = self.target.config.read_bytes()
        self.assertEqual(self.invoke('install')[0], 0)
        self.assertEqual(self.target.config.read_bytes(), before)
        (self.target.plugin / 'plugin.yaml').unlink()
        code, output = self.invoke('doctor')
        self.assertEqual(code, 1)
        self.assertIn('MISSING   plugin_entry: plugin.yaml', output)
        self.assertEqual(self.target.config.read_bytes(), before)
        self.assertEqual(self.invoke('install')[0], 0)
        extra = self.target.plugin / 'notes.txt'
        extra.write_bytes(b'not owned')
        self.assertEqual(self.invoke('uninstall')[0], 0)
        post_uninstall = self.target.config.read_bytes()
        self.assertIn(b'# Keep this comment', post_uninstall)
        self.assertNotIn(b'allow_gateway_injection', post_uninstall)
        self.assertNotIn(b'evolis', post_uninstall)
        self.assertIn(b'other', post_uninstall)
        self.assertEqual(self.invoke('uninstall')[0], 0)
        self.assertEqual(self.target.config.read_bytes(), post_uninstall)
        self.assertEqual(extra.read_bytes(), b'not owned')
        self.assertEqual(run.read_bytes(), b'{"seq":1}\n')
        self.assertEqual(ordinary_config.read_bytes(), b'ordinary: true\n')

    def test_missing_profile_is_read_only_for_doctor_and_uninstall(self):
        self.assertEqual(self.invoke('doctor')[0], 1)
        self.assertEqual(self.invoke('uninstall')[0], 0)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_uses_native_profile_creation_without_cloning(self):
        def native(command, **kwargs):
            self.assertEqual(kwargs['env']['HERMES_HOME'], str(self.root))
            self.assertNotIn('HERMES_TUI_GATEWAY_URL', kwargs['env'])
            if command[-1] == '--help':
                return CompletedProcess(command, 0, stdout=b'--no-credentials')
            self.assertEqual(command[-7:], ['default', 'profile', 'create', 'evolis',
                                           '--no-alias', '--no-credentials', '--no-skills'])
            self.target.home.mkdir(parents=True)
            self.target.config.write_bytes(b'{}\n')

        with patch('evolis.lifecycle.subprocess.run', side_effect=native) as run:
            self.assertEqual(self.invoke('install')[0], 0)
            self.assertEqual(self.invoke('install')[0], 0)
            self.assertEqual(run.call_count, 2)

    def test_legacy_creation_never_uses_live_root_as_seed(self):
        (self.root / 'config.yaml').write_text('model: never-copy-this', encoding='utf-8')
        (self.root / 'auth.json').write_text('test sentinel', encoding='utf-8')

        def native(command, **kwargs):
            if command[-1] == '--help':
                return CompletedProcess(command, 0, stdout=b'--no-skills')
            staging = Path(kwargs['env']['HERMES_HOME'])
            self.assertFalse(staging.is_relative_to(self.root))
            self.assertEqual(list(staging.iterdir()), [])
            self.assertEqual(command[-4:], ['create', 'evolis', '--no-alias', '--no-skills'])
            self.assertEqual(command[1:3], ['-I', '-c'])
            self.assertEqual(Path(command[4]), staging)
            fake_constants = SimpleNamespace(get_default_hermes_root=lambda: staging)
            plugins_context = SimpleNamespace(PluginContext=SimpleNamespace(inject_message=lambda: None))
            with patch.dict(sys.modules, {'hermes_constants': fake_constants,
                                         'hermes_cli.plugins_context': plugins_context}), \
                    patch('sys.argv', ['-c', *command[4:]]), patch('runpy.run_module') as entry:
                exec(command[3], {})
                entry.assert_called_once_with('hermes_cli.main', run_name='__main__', alter_sys=True)
                self.assertEqual(sys.argv[1:], command[5:])
            (staging / 'profiles' / 'evolis').mkdir(parents=True)

        with patch('evolis.lifecycle.subprocess.run', side_effect=native) as run:
            self.assertEqual(self.invoke('install')[0], 0)
            self.assertEqual(self.invoke('doctor')[0], 0)
            self.assertEqual(run.call_count, 2)
        self.assertEqual(self.target.config.read_text().count('never-copy-this'), 0)
        self.assertFalse((self.target.home / 'auth.json').exists())
        self.assertEqual(list(self.target.home.parent.iterdir()), [self.target.home])

    def test_legacy_creation_rejects_wrong_resolved_root_before_running_cli(self):
        def native(command, **kwargs):
            if command[-1] == '--help':
                return CompletedProcess(command, 0, stdout=b'--no-skills')
            fake_constants = SimpleNamespace(get_default_hermes_root=lambda: self.root)
            with patch.dict(sys.modules, hermes_constants=fake_constants), \
                    patch('sys.argv', ['-c', *command[4:]]), patch('runpy.run_module') as entry:
                with self.assertRaisesRegex(SystemExit, 'did not honor isolated profile creation'):
                    exec(command[3], {})
                entry.assert_not_called()
            raise CalledProcessError(1, command)

        with patch('evolis.lifecycle.subprocess.run', side_effect=native) as run:
            with self.assertRaises(CalledProcessError):
                self.invoke('install')
            self.assertEqual(run.call_count, 2)
        self.assertFalse(self.target.home.exists())

    def test_never_adopts_existing_unmarked_profile(self):
        self.target.home.mkdir(parents=True)
        self.target.config.write_bytes(b'foreign: true\n')
        for command in ('doctor', 'install', 'uninstall'):
            code, output = self.invoke(command)
            self.assertEqual(code, 1)
            self.assertIn('not managed by Evolis', output)
        self.assertEqual(self.target.config.read_bytes(), b'foreign: true\n')
        self.assertFalse(self.target.marker.exists())

    def test_does_not_overwrite_or_delete_changed_entry(self):
        self.managed()
        self.assertEqual(self.invoke('install')[0], 0)
        changed = self.target.plugin / '__init__.py'
        changed.write_bytes(b'# modified\n')
        for command in ('doctor', 'install', 'uninstall'):
            code, output = self.invoke(command)
            self.assertEqual(code, 1)
            self.assertIn('modified or foreign plugin file', output)
        self.assertEqual(changed.read_bytes(), b'# modified\n')

    def test_recognizes_exact_pr02_payload_for_upgrade_and_uninstall(self):
        self.managed()
        self.assertEqual(self.invoke('install')[0], 0)
        old = {
            '__init__.py': b'"""Hermes plugin entry for the Evolis installer (no hooks or tools in PR02)."""\n\n\n'
                           b'def register(ctx):\n'
                           b'    """Allow Hermes to load the entry; hook and tool registration land separately."""\n',
            'plugin.yaml': b'name: evolis\nversion: 0.1.0\ndescription: Evolis workflow integration\n',
        }
        before = self.target.config.read_bytes()
        for name, data in old.items():
            (self.target.plugin / name).write_bytes(data)
        code, output = self.invoke('doctor')
        self.assertEqual(code, 1)
        self.assertIn('upgrade required', output)
        for name, data in old.items():
            self.assertEqual((self.target.plugin / name).read_bytes(), data)
        self.assertEqual(self.invoke('install')[0], 0)
        self.assertEqual(self.target.config.read_bytes(), before)
        for name in old:
            self.assertEqual((self.target.plugin / name).read_bytes(), (PAYLOAD / name).read_bytes())
        for name, data in old.items():
            (self.target.plugin / name).write_bytes(data)
        self.assertEqual(self.invoke('uninstall')[0], 0)
        for name in old:
            self.assertFalse((self.target.plugin / name).exists())

    def test_upgrades_shipped_024_manifest(self):
        self.managed()
        self.target.plugin.mkdir(parents=True)
        installed = self.target.plugin / 'plugin.yaml'
        installed.write_bytes((Path(__file__).with_name('fixtures') / 'plugin-0.2.4.yaml').read_bytes())
        self.assertEqual(self.invoke('install')[0], 0)
        self.assertEqual(self.target.payload()[0], 'OK')
        self.assertEqual(installed.read_bytes(), (PAYLOAD / 'plugin.yaml').read_bytes())

    def test_recognizes_shipped_pr12_entry_only_at_its_owned_path(self):
        shipped = '7bfb99c31f404966eab5fcb439293d7b3e8fdc0784d08fdac82b7beb7da24985'
        self.assertEqual([name for name, digests in LEGACY_PAYLOAD.items() if shipped in digests],
                         ['__init__.py'])

    def test_rejects_redirected_profile(self):
        self.target.home.parent.mkdir(parents=True)
        elsewhere = self.root / 'ordinary'
        elsewhere.mkdir()
        try:
            self.target.home.symlink_to(elsewhere, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f'symlinks unavailable: {exc}')
        with self.assertRaisesRegex(LifecycleError, 'redirected path'):
            Installation(self.root, Path(sys.executable))

    def test_permission_conflict_does_not_enable_plugin(self):
        self.managed()
        manual = b'plugins: {entries: {evolis: {allow_gateway_injection: false}}}\n'
        self.target.config.write_bytes(manual)
        self.assertEqual(self.invoke('install')[0], 1)
        self.assertEqual(self.target.config.read_bytes(), manual)
        self.assertFalse(self.target.plugin.exists())

    def test_cli_doctor_and_uninstall_do_not_create_missing_profile(self):
        from evolis.cli import main

        env = {'HERMES_PYTHON': sys.executable}
        with patch.dict('os.environ', env), patch('evolis.lifecycle.resolve_root', return_value=self.root):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(['doctor']), 1)
                self.assertEqual(main(['uninstall']), 0)
        self.assertFalse(self.target.home.exists())
