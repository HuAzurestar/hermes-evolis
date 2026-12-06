"""Compatibility checks across the CLI entry point and its command domains."""

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from evolis.surfaces.cli.cli import main
from evolis.surfaces.dashboard import preview_serve
from evolis.surfaces.dashboard.dashboard import DEFAULT_PORT


class CliDomainDispatchTests(unittest.TestCase):
    def test_source_retry_retains_original_argv_for_lazy_domain_imports(self):
        source = Path('/source-checkout')
        domains = (
            ('run_commands', ['workflow', 'list', '--profile-root', '/offline']),
            ('run_commands', ['run', 'stop', 'run-id', '--profile-root', '/offline']),
            ('trajectory_commands', ['trajectory', 'stats', '--profile-root', '/offline',
                                     '--outcome-kind', 'task.checkout']),
            ('dashboard_commands', ['dashboard', '--hooks-only', '--pricing', '/rates.json']),
        )
        for domain, args in domains:
            with self.subTest(args=args), patch(
                f'evolis.surfaces.cli.{domain}.import_module', side_effect=ModuleNotFoundError(name='ruamel.yaml')
            ), patch('evolis.cli.updates.package_version', return_value='0.0.0'), \
                    patch('evolis.bootstrap.retry_source', return_value=7) as retry:
                self.assertEqual(main(args, source_dir=source), 7)
                retry.assert_called_once_with(source, args)

    def test_remote_dashboard_checks_fixture_root_before_serving(self):
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp) / 'hermes'
            fixture = Path(temp) / 'fixture'
            active = data / 'profiles' / 'evolis'
            with patch('evolis.cli._dashboard_homes', return_value=(data, 'evolis')), \
                    patch.dict('evolis.cli.os.environ', {'HERMES_HOME': str(active)}), \
                    patch.object(preview_serve, 'ensure_fixture_root', return_value=fixture) as ensure, \
                    patch.object(preview_serve, 'serve_remote_preview') as serve, \
                    patch('evolis.cli.serve') as serve_local:
                args = ['dashboard', '--public-origin', 'https://example.test',
                        '--allow-tailscale-user', 'user@example.test', '--tailscale-direct']
                with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as exit_info:
                    main(args)
                self.assertEqual(exit_info.exception.code, 2)
                self.assertIn('remote preview requires one disposable --profile-root', err.getvalue())
                ensure.assert_not_called()
                serve.assert_not_called()

                for options, port in (([], DEFAULT_PORT), (['--port', '0'], 0)):
                    with self.subTest(options=options):
                        ensure.reset_mock()
                        serve.reset_mock()
                        self.assertEqual(main([*args, '--profile-root', str(fixture), *options]), 0)
                        ensure.assert_called_once_with(fixture, data, str(active),
                                                       scratch=active.resolve() / 'cache/scratch')
                        serve.assert_called_once_with(fixture, port, 'https://example.test', '',
                                                     ['user@example.test'], direct=True)
                serve_local.assert_not_called()
