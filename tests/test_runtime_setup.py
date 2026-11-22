from hashlib import sha256
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from evolis.bootstrap import source_python, venv_python
from evolis.hermes_runtime import discover_runtime, recorded_python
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
            probe.return_value = self.root / 'different-home'
            with self.assertRaisesRegex(LifecycleError, 'no compatible runtime'):
                discover_runtime(launcher)
        (state / 'facts.json').write_text(json.dumps({'packages': {'venv': {'environment': str(self.root)}}}))
        (self.root / 'pyvenv.cfg').touch()
        self.assertIsNone(recorded_python(project, self.root))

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
