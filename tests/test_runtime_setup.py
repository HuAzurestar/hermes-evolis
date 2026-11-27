from hashlib import sha256
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from evolis.bootstrap import source_python, venv_python
from evolis.hermes_runtime import _UV_CONSOLE_SCRIPT, discover_runtime, recorded_python, reported_project
from evolis.lifecycle import LifecycleError


class RuntimeSetupTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

    def test_selects_committed_generation_and_checks_same_data_root(self):
        project = self.root / 'Hermes checkout'
        launcher = project / '.hermes/bin/hermes'
        launcher.parent.mkdir(parents=True)
        launcher.touch()
        forwarder = self.root / 'user bin/hermes'
        forwarder.parent.mkdir()
        forwarder.touch()
        key = sha256(str(project).encode()).hexdigest()[:16]
        state = self.root / 'installs' / key
        old = state / 'environments/old/venv'
        active = state / 'environments/active/venv'
        for directory in (old, active):
            python = venv_python(directory)
            python.parent.mkdir(parents=True)
            python.touch()
            (directory / 'pyvenv.cfg').touch()
        (state / 'facts.json').write_text(json.dumps({'packages': {'venv': {'environment': str(active)}}}))
        with patch('evolis.hermes_runtime.cli_root', return_value=self.root), \
                patch('evolis.hermes_runtime.resolve_root', return_value=self.root) as probe:
            self.assertEqual(discover_runtime(launcher), (self.root, venv_python(active)))
            probe.assert_called_once_with(venv_python(active))
            probe.reset_mock()
            report = json.dumps(['bootstrap-python', '-I', '-c', f'sys.path.insert(0, {str(project)!r})'])
            with patch('evolis.hermes_runtime.subprocess.run', return_value=subprocess.CompletedProcess([], 0, report)) as run:
                self.assertEqual(discover_runtime(forwarder), (self.root, venv_python(active)))
                self.assertEqual(run.call_args.args[0], [str(forwarder), '--print-runtime-command'])
                probe.assert_called_once_with(venv_python(active))
            probe.return_value = self.root / 'different-home'
            with self.assertRaisesRegex(LifecycleError, 'no compatible runtime'):
                discover_runtime(launcher)
        (state / 'facts.json').write_text(json.dumps({'packages': {'venv': {'environment': str(self.root)}}}))
        (self.root / 'pyvenv.cfg').touch()
        self.assertIsNone(recorded_python(project, self.root))

    def test_runtime_report_does_not_evaluate_dynamic_paths(self):
        target = self.root / 'not-created'
        code = f'sys.path.insert(0, open({str(target)!r}, "w").name)'
        report = json.dumps(['bootstrap-python', '-I', '-c', code])
        with patch('evolis.hermes_runtime.subprocess.run', return_value=subprocess.CompletedProcess([], 0, report)):
            self.assertIsNone(reported_project(self.root / 'hermes'))
        self.assertFalse(target.exists())

    def test_direct_console_skips_report_only_for_matching_runtime_and_exact_script(self):
        launcher = self.root / 'hermes'
        python = self.root / 'python'
        python.touch()
        launcher.write_bytes(_UV_CONSOLE_SCRIPT)
        with patch('evolis.hermes_runtime.cli_root', return_value=self.root) as cli, \
                patch('evolis.hermes_runtime.resolve_root', return_value=self.root) as probe, \
                patch('evolis.hermes_runtime.reported_project', return_value=None) as report:
            self.assertEqual(discover_runtime(launcher), (self.root, python))
            cli.assert_called_once_with(launcher)
            probe.assert_called_once_with(python)
            report.assert_not_called()
            probe.return_value = self.root / 'wrong-root'
            with self.assertRaisesRegex(LifecycleError, 'no compatible runtime'):
                discover_runtime(launcher)
            report.assert_called_once_with(launcher)
            report.reset_mock()
            probe.return_value = self.root
            launcher.write_bytes(_UV_CONSOLE_SCRIPT + b'# not the known entry point\n')
            self.assertEqual(discover_runtime(launcher), (self.root, python))
            report.assert_called_once_with(launcher)

    def test_failed_dependency_install_does_not_publish_or_change_user_venv(self):
        existing = self.root / '.venv'
        existing.mkdir()
        marker = existing / 'user-file'
        marker.touch()
        with patch('evolis.bootstrap.subprocess.run', side_effect=[None, subprocess.CalledProcessError(1, 'pip')]):
            with self.assertRaises(subprocess.CalledProcessError):
                source_python(self.root)
        self.assertEqual(list(self.root.iterdir()), [existing])
        self.assertTrue(marker.is_file())
