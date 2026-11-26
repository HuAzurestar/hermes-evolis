import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from evolis.cli import main
from evolis.profile import OWNER, OWNER_FILE


class ProfileDefaultsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve() / '配置 with spaces'
        self.root.mkdir()
        self.config = self.root / 'config.yaml'
        self.config.write_text('{}', encoding='utf-8')
        self.launcher = self.root.parent / 'launcher with spaces' / ('hermes.exe' if os.name == 'nt' else 'hermes')
        self.reply = subprocess.CompletedProcess([], 0, stdout=f'{self.config}\r\n', stderr='')

    def invoke(self, argv):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = main(argv)
        return code, stdout.getvalue()

    def assert_usage_error(self, argv, expected):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as error:
            main(argv)
        self.assertEqual(error.exception.code, 2)
        self.assertIn(expected, stderr.getvalue())

    def test_default_workflow_list_asks_hermes_explicitly_for_evolis(self):
        with patch.dict(os.environ, {'EVOLIS_PROFILE': 'unrelated', 'HERMES_HOME': 'custom-home'}), \
                patch('evolis.cli.shutil.which', return_value=str(self.launcher)), \
                patch('evolis.cli.subprocess.run', return_value=self.reply) as run:
            code, result = self.invoke(['workflow', 'list', '--json'])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(result)['workflows'], [])
        self.assertEqual(run.call_args.args[0], [str(self.launcher), '--profile', 'evolis', 'config', 'path'])
        self.assertEqual(run.call_args.kwargs['env']['HERMES_HOME'], 'custom-home')
        self.assertEqual(run.call_args.kwargs['env']['PYTHONIOENCODING'], 'utf-8')

    def test_dashboard_defaults_to_the_run_view_and_named_profile_can_override(self):
        homes = self.root / 'profiles'
        for name in ('evolis', 'alternate'):
            home = homes / name
            home.mkdir(parents=True)
            (home / 'config.yaml').touch()
            (home / OWNER_FILE).write_bytes(OWNER)
        def resolve(command, **kwargs):
            return subprocess.CompletedProcess(command, 0, stdout=str(homes / command[2] / 'config.yaml'))

        with patch.dict(os.environ, {'EVOLIS_PROFILE': 'alternate'}), \
                patch('evolis.cli.shutil.which', return_value=str(self.launcher)), \
                patch('evolis.cli.subprocess.run', side_effect=resolve) as run, \
                patch('evolis.cli.serve') as serve:
            self.assertEqual(main(['dashboard']), 0)
            serve.assert_called_once_with(8765, homes / 'evolis')
            self.assertEqual(run.call_args.args[0][2], 'evolis')
            self.assertEqual(main(['dashboard', '--profile', 'alternate', '--port', '0']), 0)
            serve.assert_called_with(0, homes / 'alternate')
            self.assertEqual(run.call_args.args[0][2], 'alternate')

    def test_hooks_dashboard_and_direct_path_do_not_call_hermes(self):
        with patch('evolis.cli.shutil.which', return_value=None) as which, patch('evolis.cli.serve') as serve:
            self.assertEqual(main(['dashboard', '--hooks-only', '--port', '0']), 0)
            serve.assert_called_once_with(0, None)
            self.assertEqual(main(['dashboard', '--profile-root', str(self.root)]), 0)
            serve.assert_called_with(8765, self.root)
            code, result = self.invoke(['run', 'list', '--profile-root', str(self.root), '--json'])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(result)['runs'], [])
            which.assert_not_called()

    def test_missing_or_ambiguous_profile_does_not_start_dashboard(self):
        with patch('evolis.cli.serve') as serve, patch('evolis.cli.shutil.which', return_value=None):
            self.assert_usage_error(['dashboard'], 'Hermes command not found on PATH')
            serve.assert_not_called()
        for reply in (subprocess.CompletedProcess([], 7, stdout=str(self.config)),
                      subprocess.CompletedProcess([], 0, stdout=f'warning\n{self.config}'),
                      subprocess.CompletedProcess([], 0, stdout=str(self.root / 'missing' / 'config.yaml'))):
            with self.subTest(reply=reply), patch('evolis.cli.serve') as serve, \
                    patch('evolis.cli.shutil.which', return_value=str(self.launcher)), \
                    patch('evolis.cli.subprocess.run', return_value=reply):
                self.assert_usage_error(['dashboard', '--profile', 'absent'], 'could not resolve an existing Hermes Profile')
                serve.assert_not_called()

    def test_controls_require_an_explicit_profile_and_conflicting_flags_are_rejected(self):
        with patch('evolis.cli.shutil.which') as which, patch('evolis.cli._execution_command') as control:
            for action in ('stop', 'resume', 'takeover'):
                extra = ['--session-id', 'example', '--expected-revision', '1'] if action == 'takeover' else []
                self.assert_usage_error(['run', action, 'example', *extra], 'one of the arguments')
            self.assert_usage_error(['dashboard', '--hooks-only', '--profile', 'evolis'], 'not allowed with')
            self.assert_usage_error(['workflow', 'list', '--profile', 'evolis', '--profile-root', str(self.root)],
                                    'not allowed with')
            control.assert_not_called()
            which.assert_not_called()

    def test_named_control_resolves_before_using_the_existing_control_path(self):
        with patch('evolis.cli.shutil.which', return_value=str(self.launcher)), \
                patch('evolis.cli.subprocess.run', return_value=self.reply), \
                patch('evolis.cli._execution_command', return_value=8) as control:
            self.assertEqual(main(['run', 'stop', 'example', '--profile', 'disposable']), 8)
            self.assertEqual(control.call_args.args[0].profile_root, self.root)
