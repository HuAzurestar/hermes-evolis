import contextlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import call, patch

from evolis.cli import main
from evolis.profile import OWNER, OWNER_FILE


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

    def profile_config(self, profile):
        home = Path.cwd().resolve() / 'profiles' / profile
        home.mkdir(parents=True, exist_ok=True)
        (home / OWNER_FILE).write_bytes(OWNER)
        config = home / 'config.yaml'
        config.touch()
        return str(config)

    def assert_launch(self, args, executable, profile, status=0, extra_env=None):
        with patch('evolis.cli.subprocess.run') as run:
            run.side_effect = [subprocess.CompletedProcess([], 0, stdout=self.profile_config(profile)),
                               subprocess.CompletedProcess([], 0, stdout='{"default":"ready"}'),
                               subprocess.CompletedProcess([], status)]
            self.assertEqual(main(args), status)
            prefix = [str(executable), '-I', '-m', 'hermes_cli.main', '--profile', profile]
            env = {**os.environ, **(extra_env or {})}
            self.assertEqual(run.call_args_list, [
                call([*prefix, 'config', 'path'], env={**os.environ, 'PYTHONIOENCODING': 'utf-8'},
                     capture_output=True, encoding='utf-8-sig', timeout=20, check=False),
                call([*prefix, 'config', 'get', 'model', '--json'], env=env,
                     stdout=subprocess.PIPE, encoding='utf-8', check=False),
                call([*prefix, '--tui'], env=env, check=False),
            ])

    def assert_error(self, args, message, **kwargs):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as failure:
            main(args, **kwargs)
        self.assertEqual(failure.exception.code, 2)
        self.assertIn(message, stderr.getvalue())

    def test_help_without_configuration(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), self.assertRaises(SystemExit) as help_exit:
            main(['--help'])
        self.assertEqual(help_exit.exception.code, 0)
        self.assertIn('start', stdout.getvalue())

    def test_environment_path_with_spaces_and_explicit_profile(self):
        os.environ['HERMES_PYTHON'] = str(self.executable)
        self.assert_launch(['start'], self.executable, 'evolis')
        self.assert_launch(['start', '--profile', 'cli-test'], self.executable, 'cli-test', status=7)

    def test_process_environment_overrides_dotenv(self):
        self.config('HERMES_PYTHON=missing.exe\n')
        os.environ['HERMES_PYTHON'] = sys.executable
        self.assert_launch(['start'], Path(sys.executable), 'evolis')

    def test_default_profile_is_passed_explicitly(self):
        os.environ['HERMES_PYTHON'] = sys.executable
        self.assert_launch(['start'], Path(sys.executable), 'evolis')

    def test_profile_environment_overrides_default_but_not_explicit_flag(self):
        os.environ['HERMES_PYTHON'] = sys.executable
        self.config('EVOLIS_PROFILE=dotenv-test\n')
        with self.subTest(source='dotenv'):
            self.assert_launch(['start'], Path(sys.executable), 'evolis')
        os.environ['EVOLIS_PROFILE'] = 'env-test'
        with self.subTest(source='environment'):
            self.assert_launch(['start'], Path(sys.executable), 'env-test')
        with self.subTest(source='explicit flag'):
            args = ['start', '--profile', 'evolis-test001']
            self.assert_launch(args, Path(sys.executable), 'evolis-test001')

    def test_source_without_dependencies_requests_automatic_setup(self):
        source = Path.cwd().resolve() / 'src'
        with patch.dict(sys.modules, {'dotenv': None}), patch('evolis.bootstrap.retry_source', return_value=7) as retry:
            for command in ('install', 'doctor', 'uninstall'):
                with self.subTest(command=command):
                    self.assertEqual(main([command], source_dir=source), 7)
            self.assertEqual(retry.call_args_list, [call(source, [cmd]) for cmd in ('install', 'doctor', 'uninstall')])

    def test_source_retries_management_with_checkout_venv(self):
        checkout = Path.cwd().resolve() / 'checkout with spaces'
        venv = checkout / '.venv'
        python = venv / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
        python.parent.mkdir(parents=True)
        python.touch()
        (venv / 'pyvenv.cfg').touch()
        source = checkout / 'src'
        with patch.dict(sys.modules, {'dotenv': None}), patch('evolis.bootstrap.usable', side_effect=lambda p: p == venv), \
                patch('evolis.cli.subprocess.run') as run:
            for command in ('install', 'doctor', 'uninstall'):
                with self.subTest(command=command):
                    run.return_value = subprocess.CompletedProcess([], 7)
                    self.assertEqual(main([command], source_dir=source), 7)
                    args = run.call_args.args[0]
                    self.assertEqual(args[:3], [str(python), '-I', '-c'])
                    self.assertEqual(args[4:], [str(source), command])
            self.assertEqual(run.call_count, 3)

    def test_missing_interpreter_config(self):
        with patch('evolis.cli.shutil.which', return_value=None):
            self.assert_error(['start'], 'Hermes command not found on PATH')

    def test_start_defaults_to_native_launcher(self):
        launcher = Path.cwd() / 'hermes launcher'
        with patch('evolis.cli.shutil.which', return_value=str(launcher)) as which, \
                patch('evolis.cli.subprocess.run') as run:
            run.side_effect = [subprocess.CompletedProcess([], 0, stdout=self.profile_config('evolis')),
                               subprocess.CompletedProcess([], 0, stdout='"ready"'),
                               subprocess.CompletedProcess([], 0)]
            self.assertEqual(main(['start']), 0)
            which.assert_called_once_with('hermes')
            self.assertEqual(run.call_args.args[0], [str(launcher), '--profile', 'evolis', '--tui'])

    def test_management_without_override_uses_verified_runtime(self):
        launcher = Path.cwd() / 'hermes launcher'
        with patch('evolis.cli.shutil.which', return_value=str(launcher)), \
                patch('evolis.hermes_runtime.discover_runtime', return_value=(Path.cwd(), self.executable)) as discover, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(['uninstall']), 0)
        discover.assert_called_once_with(launcher)

    def test_bad_interpreter_path(self):
        os.environ['HERMES_PYTHON'] = 'missing.exe'
        self.assert_error(['start'], 'HERMES_PYTHON is not a file')

    def test_launch_error_identifies_setting(self):
        os.environ['HERMES_PYTHON'] = str(self.executable)
        with patch('evolis.cli.subprocess.run', side_effect=PermissionError('cannot execute')):
            self.assert_error(['start'], 'cannot launch HERMES_PYTHON')

    def test_invalid_profile_never_launches(self):
        with patch('evolis.cli.subprocess.run') as run:
            self.assert_error(['start', '--profile=--bogus'], 'valid Hermes profile name')
        run.assert_not_called()

    def test_built_tui_outside_python_workspace(self):
        directory = Path.cwd().resolve() / 'checkout ui-tui'
        (directory / 'dist').mkdir(parents=True)
        (directory / 'dist' / 'entry.js').touch()
        os.environ['HERMES_PYTHON'] = str(self.executable)
        root = Path(self.profile_config('evolis')).parent
        (root / 'evolis.yaml').write_text(f'hermes_tui_dir: "{directory.as_posix()}"\n', encoding='utf-8')
        for args in (['start'], ['start', '--profile', 'evolis']):
            self.assert_launch(args, self.executable, 'evolis', extra_env={'HERMES_TUI_DIR': str(directory)})

    def test_empty_model_stops_before_tui(self):
        os.environ['HERMES_PYTHON'] = str(self.executable)
        for empty in ('""', '{"provider":"auto"}'):
            responses = [subprocess.CompletedProcess([], 0, stdout=self.profile_config('evolis')),
                         subprocess.CompletedProcess([], 0, stdout=empty)]
            with patch('evolis.cli.subprocess.run', side_effect=responses) as run:
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    self.assertEqual(main(['start']), 1)
                self.assertIn('hermes --profile evolis model', stderr.getvalue())
                self.assertNotIn('--tui', run.call_args.args[0])
                self.assertEqual(run.call_count, 2)
