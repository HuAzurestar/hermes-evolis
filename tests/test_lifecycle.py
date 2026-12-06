import contextlib
from hashlib import sha256
from subprocess import CalledProcessError, CompletedProcess, run
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from evolis.lifecycle import (FILES, PLUGIN_RECEIPT, Installation, LEGACY_PAYLOAD, LifecycleError,
                              OWNER, PAYLOAD, POLA99_UPGRADE_PAYLOAD, atomic_write, lifecycle,
                              payload_bytes, payload_state, resolve_root)


class LifecycleTests(unittest.TestCase):
    def test_pola99_release_digests_are_recognized_only_for_their_path(self):
        for name, digests in POLA99_UPGRADE_PAYLOAD.items():
            self.assertIn(name, FILES)
            for digest in digests:
                with self.subTest(name=name, digest=digest), patch('evolis.lifecycle_payload.sha256') as sha:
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
from evolis.adapters.hermes import external_await as canonical
assert external_await is canonical
assert Path(canonical.__file__).relative_to(plugin).as_posix() == 'adapters/hermes/external_await.py'
os.environ.pop('EVOLIS_ALLOW_LOCAL_CLI_WAKE', None)
assert external_await.resume_profile_session(plugin.parent, '', '') == {
    'status': 'disabled', 'reason': 'disabled',
}
"""
        probe = run([sys.executable, '-I', '-c', script, str(self.target.plugin)],
                    cwd=self.root, capture_output=True, text=True, timeout=15)
        self.assertEqual(probe.returncode, 0, probe.stderr)

    def test_config_admission_under_standalone_namespace(self):
        self.managed()
        self.assertEqual(self.invoke('install')[0], 0)
        script = """
import importlib.abc
import importlib.util
import os
from pathlib import Path
import sys

class NoHostPackage(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'evolis' or fullname.startswith('evolis.'):
            raise AssertionError(f'plugin tried to import the host package: {fullname}')

sys.meta_path.insert(0, NoHostPackage())
plugin = Path(sys.argv[1])
spec = importlib.util.spec_from_file_location('installed_evolis', plugin / '__init__.py',
                                               submodule_search_locations=[str(plugin)])
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
from installed_evolis import host_signals
from installed_evolis.adapters.hermes import external_await
from installed_evolis.core.config import snapshot
from installed_evolis.core.session_binding import SessionBinding
from installed_evolis.workflows.math_paper import math_git_identity
os.environ['EVOLIS_WAKE_HOST_ID'] = 'standalone-host'
os.environ['EVOLIS_ALLOW_LOCAL_CLI_WAKE'] = '0'
assert host_signals.wake_host_id() == 'standalone-host'
assert external_await.resume_profile_session(plugin.parent, '', '') == {'status': 'disabled', 'reason': 'disabled'}
service = SessionBinding(plugin.parent)
assert isinstance(service.config.pin(), snapshot.ProfileSnapshot)
assert service.config.pin().project_registry() == ({}, {}, {})
worker = external_await.ExternalAwait(service, None, lambda: True)
(service.profile_root / 'evolis.yaml').write_text('allow_local_cli_wake: true\\n', encoding='utf-8')
service.config.reload()
assert worker.resume(service.profile_root, '', '')['reason'] == 'disabled'
del os.environ['EVOLIS_ALLOW_LOCAL_CLI_WAKE']
service.config.reload()
assert worker.resume(service.profile_root, '', '')['reason'] in ('invalid_session_id', 'unsupported_platform')
assert math_git_identity.__package__.startswith('installed_evolis.')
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

    def test_resolve_root_decodes_runtime_probe_output(self):
        expected = self.root / 'Hermes data'
        output = 'runtime startup notice\n' + json.dumps(str(expected)) + '\n'
        python = Path(sys.executable)
        env = {'PATH': str(python.parent)}
        with patch('evolis.lifecycle.subprocess.run', return_value=CompletedProcess([], 0, output, '')) as run:
            self.assertEqual(resolve_root(python, env), expected)
        self.assertEqual(run.call_args.args[0][:3], [str(python), '-I', '-c'])
        self.assertEqual(run.call_args.kwargs['env'], env)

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
        # Matching hard-coded hashes cannot override a present receipt.
        self.assertIn('modified or foreign plugin file', self.invoke('install')[1])
        receipt = self.target.plugin / PLUGIN_RECEIPT
        receipt.unlink()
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
        receipt.unlink()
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

    def install_prior_payload(self):
        self.managed()
        self.target.running_version = '0.2.12'
        prior = {'__init__.py': b'# prior entry\n# second line\n', 'workspace.py': b'# prior workspace\n'}
        # Use the installer to generate the original receipt; these files have
        # never been in the hard-coded compatibility tables.
        def read_prior(name):
            return prior[name] if name in prior else payload_bytes(name)

        with patch('evolis.lifecycle_payload.payload_bytes', side_effect=read_prior):
            self.assertEqual(self.invoke('install')[0], 0)
        self.target.running_version = '0.2.13'
        return self.target.plugin / PLUGIN_RECEIPT, prior

    def test_upgrades_receipted_payload_and_refreshes_all_digests(self):
        receipt, prior = self.install_prior_payload()
        plugin = self.target.plugin
        entry = plugin / '__init__.py'
        entry.write_bytes(prior[entry.name].replace(b'\n', b'\r\n'))
        (plugin / 'profile.py').unlink()  # Missing files are also repaired.
        unchanged = plugin / 'plugin.yaml'
        windows_yaml = payload_bytes(unchanged.name).replace(b'\r\n', b'\n').replace(b'\n', b'\r\n')
        unchanged.write_bytes(windows_yaml)
        before = receipt.read_bytes()
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            code, output = self.invoke('doctor')
        self.assertEqual(code, 1)
        self.assertIn('__init__.py (upgrade required)', output)
        self.assertIn('workspace.py (upgrade required)', output)
        self.assertIn('plugin (0.2.12)', stderr.getvalue())
        self.assertEqual(receipt.read_bytes(), before)
        self.assertEqual(entry.read_bytes(), prior[entry.name].replace(b'\n', b'\r\n'))
        self.assertEqual(self.invoke('install')[0], 0)
        self.assertEqual(unchanged.read_bytes(), windows_yaml)
        self.assertEqual(json.loads(receipt.read_bytes()), {
            'schema': 'evolis.plugin-version/v1', 'version': '0.2.13',
            'files': {name: sha256(payload_bytes(name).replace(b'\r\n', b'\n')).hexdigest() for name in FILES},
        })
        for name in set(FILES) - {unchanged.name}:
            self.assertEqual((plugin / name).read_bytes(), payload_bytes(name), name)
        self.assertEqual(self.invoke('doctor')[0], 0)
        with patch('evolis.lifecycle.atomic_write') as config_write, \
                patch('evolis.lifecycle_payload.atomic_write') as payload_write:
            self.assertEqual(self.invoke('install')[0], 0)
            config_write.assert_not_called()
            payload_write.assert_not_called()

    def test_receipt_does_not_authorize_edited_or_nonuniform_bytes(self):
        receipt, prior = self.install_prior_payload()
        entry = self.target.plugin / '__init__.py'
        for data in (prior[entry.name].replace(b'prior', b'Prior'),
                     prior[entry.name].replace(b'\n', b'\r\n', 1),
                     prior[entry.name].replace(b'\n', b'\r')):
            with self.subTest(data=data):
                entry.write_bytes(data)
                before = (receipt.read_bytes(), self.target.config.read_bytes())
                for command in ('doctor', 'install', 'uninstall'):
                    code, output = self.invoke(command)
                    self.assertEqual(code, 1)
                    self.assertIn('modified or foreign plugin file', output)
                self.assertEqual(entry.read_bytes(), data)
                self.assertEqual((self.target.plugin / 'workspace.py').read_bytes(), prior['workspace.py'])
                self.assertEqual((receipt.read_bytes(), self.target.config.read_bytes()), before)

    def test_receipted_legacy_payload_can_be_uninstalled(self):
        receipt, _ = self.install_prior_payload()
        self.assertEqual(self.invoke('uninstall')[0], 0)
        self.assertFalse(receipt.exists())
        self.assertEqual([path for path in self.target.plugin.rglob('*') if not path.is_dir()], [])

    def test_accepts_safe_historical_module_without_managing_it(self):
        receipt, _ = self.install_prior_payload()
        retired = self.target.plugin / 'retired_module_1.py'
        data = b'# no longer shipped\n'
        retired.write_bytes(data)
        record = json.loads(receipt.read_bytes())
        record['files'][retired.name] = sha256(data).hexdigest()
        receipt.write_text(json.dumps(record), encoding='utf-8')
        self.assertEqual(self.invoke('install')[0], 0)
        self.assertNotIn(retired.name, json.loads(receipt.read_bytes())['files'])
        self.assertEqual(self.invoke('uninstall')[0], 0)
        self.assertEqual(retired.read_bytes(), data)

    def test_invalid_receipt_blocks_even_with_current_payload(self):
        self.managed()
        self.assertEqual(self.invoke('install')[0], 0)
        receipt = self.target.plugin / PLUGIN_RECEIPT
        good = json.loads(receipt.read_bytes())
        cases = [b'not json', b'\xff', b'{"schema": 1, "schema": 2}',
                 json.dumps(dict(good, version='unknown')).encode(),
                 json.dumps(dict(good, schema='evolis.plugin-version/v2')).encode(),
                 json.dumps(dict(good, files={'__init__.py': '0' * 64})).encode(),
                 json.dumps(dict(good, files=dict(good['files'], **{'profile.py': 'z' * 64}))).encode()]
        for unsafe in ('../extra.py', '/extra.py', r'..\extra.py', 'C:extra.py', 'extra.py:stream',
                       'Plugin.yaml', 'extra.yaml', 'nul.py', 'com1.py'):
            cases.append(json.dumps(dict(good, files=dict(good['files'], **{unsafe: '0' * 64}))).encode())
        before = self.target.config.read_bytes()
        for raw in cases:
            with self.subTest(raw=raw[:65]):
                receipt.write_bytes(raw)
                for command in ('doctor', 'install', 'uninstall'):
                    code, output = self.invoke(command)
                    self.assertEqual(code, 1)
                    self.assertIn('plugin version receipt', output)
                self.assertEqual(receipt.read_bytes(), raw)
                self.assertEqual(self.target.config.read_bytes(), before)
                self.assertEqual((self.target.plugin / '__init__.py').read_bytes(), payload_bytes('__init__.py'))

    def test_nonregular_or_redirected_receipt_blocks_even_with_current_payload(self):
        self.managed()
        self.assertEqual(self.invoke('install')[0], 0)
        receipt = self.target.plugin / PLUGIN_RECEIPT
        good = receipt.read_bytes()
        receipt.unlink()
        receipt.mkdir()
        self.assertIn('not a regular Evolis plugin version receipt', self.invoke('install')[1])
        receipt.rmdir()
        other = self.root / 'receipt.json'
        other.write_bytes(good)
        try:
            receipt.symlink_to(other)
        except OSError as exc:
            self.skipTest(f'symlinks unavailable: {exc}')
        for command in ('doctor', 'install', 'uninstall'):
            code, output = self.invoke(command)
            self.assertEqual(code, 1)
            self.assertIn('refusing redirected path', output)
        self.assertTrue(receipt.is_symlink())
        self.assertEqual(other.read_bytes(), good)

    def test_reports_receipt_write_failure_and_retry_refreshes_it(self):
        receipt, _ = self.install_prior_payload()
        before = receipt.read_bytes()

        def denied(path, data):
            if path == receipt:
                raise PermissionError('test permission denied')
            atomic_write(path, data)

        with patch('evolis.lifecycle_payload.atomic_write', side_effect=denied):
            with self.assertRaisesRegex(LifecycleError, 'could not write Evolis plugin version receipt'):
                self.invoke('install')
        self.assertEqual(receipt.read_bytes(), before)
        self.assertEqual(self.invoke('install')[0], 0)
        self.assertEqual(json.loads(receipt.read_bytes())['version'], '0.2.13')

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
