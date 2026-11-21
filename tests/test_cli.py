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


class LauncherTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(directory.name)
        env = patch.dict(os.environ, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.executable = Path(directory.name) / 'Hermes runtime' / 'python.exe'
        self.executable.parent.mkdir()
        self.executable.touch()

    def config(self, contents):
        Path('.env').write_text(contents, encoding='utf-8-sig')

    def assert_launch(self, args, executable, profile, status=0):
        with patch('evolis.cli.subprocess.run') as run:
            run.return_value = subprocess.CompletedProcess([], status)
            self.assertEqual(main(args), status)
            run.assert_called_once_with(
                [str(executable), '-I', '-m', 'hermes_cli.main', '--profile', profile, '--tui'],
                check=False,
            )

    def assert_error(self, args, message):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as failure:
            main(args)
        self.assertEqual(failure.exception.code, 2)
        self.assertIn(message, stderr.getvalue())

    def test_help_without_configuration(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), self.assertRaises(SystemExit) as help_exit:
            main(['--help'])
        self.assertEqual(help_exit.exception.code, 0)
        self.assertIn('start', stdout.getvalue())

    def test_dotenv_path_with_spaces_and_explicit_profile(self):
        self.config(f'HERMES_PYTHON="{self.executable.as_posix()}"\nEVOLIS_PROFILE=dotenv-test\n')
        self.assert_launch(['start'], self.executable, 'dotenv-test')
        self.assert_launch(['start', '--profile', 'cli-test'], self.executable, 'cli-test', status=7)

    def test_process_environment_overrides_dotenv(self):
        self.config('HERMES_PYTHON=missing.exe\nEVOLIS_PROFILE=dotenv-test\n')
        os.environ.update(HERMES_PYTHON=sys.executable, EVOLIS_PROFILE='env-test')
        self.assert_launch(['start'], Path(sys.executable), 'env-test')

    def test_default_profile_is_passed_explicitly(self):
        os.environ['HERMES_PYTHON'] = sys.executable
        self.assert_launch(['start'], Path(sys.executable), 'evolis')

    def test_missing_interpreter_config(self):
        self.assert_error(['start'], 'HERMES_PYTHON is required')

    def test_bad_interpreter_path(self):
        self.config('HERMES_PYTHON=missing.exe\n')
        self.assert_error(['start'], 'HERMES_PYTHON is not a file')

    def test_launch_error_identifies_setting(self):
        os.environ['HERMES_PYTHON'] = str(self.executable)
        with patch('evolis.cli.subprocess.run', side_effect=PermissionError('cannot execute')):
            self.assert_error(['start'], 'cannot launch HERMES_PYTHON')

    def test_invalid_profile_never_launches(self):
        with patch('evolis.cli.subprocess.run') as run:
            self.assert_error(['start', '--profile=--bogus'], 'valid Hermes profile name')
        run.assert_not_called()
