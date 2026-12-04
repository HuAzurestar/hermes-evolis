import io
import os
from contextlib import redirect_stderr
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch
from urllib.request import urlopen

from evolis.adapters.hermes.lifecycle_legacy import RELEASE_CRLF, is_legacy_payload
from evolis.connectors.git.workspace import WorkspaceError, _settings
from evolis.core.config import legacy_env
from evolis.core.run_cancel import _configured_pairs
from evolis.surfaces.cli.cli import main
from test_dashboard_runs import serving


class LegacyDeprecationTests(unittest.TestCase):
    def test_exact_legacy_hash_match_warns_but_mismatch_does_not(self):
        name, digest = next(iter(RELEASE_CRLF.items()))
        with self.assertWarnsRegex(FutureWarning, 'v0.5.*to v0.4'):
            self.assertTrue(is_legacy_payload(name, digest))
        with patch('evolis.adapters.hermes.lifecycle_legacy.warnings.warn') as warn:
            self.assertFalse(is_legacy_payload(name, '0' * 64))
            warn.assert_not_called()

    def test_env_paths_share_one_warning_and_keep_precedence(self):
        with TemporaryDirectory() as directory, patch.object(legacy_env, '_warned', Event()):
            root = Path(directory).resolve()
            profile = root / 'profile'
            profile.mkdir()
            launch_env = root / '.env'
            profile_env = profile / '.env'
            with patch.dict(os.environ, {'EVOLIS_LAUNCHER_ENV_FILE': str(launch_env)}):
                with self.assertNoLogs(legacy_env.__name__, 'WARNING'), self.assertRaises(WorkspaceError):
                    _settings(profile)
                launch_env.write_text('TEST_REPO_DIR=launcher-repo\nWORKSPACE_ROOT=launcher-work\n', encoding='utf-8')
                profile_env.write_text('TEST_REPO_DIR=repo\nWORKSPACE_ROOT=work\n', encoding='utf-8')
                pair = (profile / 'repo', profile / 'work')
                with self.assertLogs(legacy_env.__name__, 'WARNING') as log, \
                        patch('evolis.surfaces.cli.cli.Path.cwd', return_value=root), \
                        patch('evolis.surfaces.cli.cli.shutil.which', return_value='/fixture/hermes'), \
                        patch('evolis.surfaces.cli.cli._named_profile_root', return_value=profile), \
                        patch('evolis.adapters.hermes.lifecycle.profile_drift', return_value=[]), \
                        patch('evolis.surfaces.cli.cli.launch_tui', return_value=0) as launch, \
                        patch.dict(os.environ, {'HERMES_PYTHON': ''}):
                    self.assertEqual(_settings(profile), pair)
                    self.assertEqual(_configured_pairs(profile), {pair})
                    self.assertEqual(main(['start']), 0)
                    self.assertEqual(launch.call_args.args[-1], launch_env)
                    profile_env.unlink()
                    self.assertEqual(_settings(profile), (root / 'launcher-repo', root / 'launcher-work'))
                self.assertEqual(len(log.records), 1)
                self.assertIn('evolis config migrate', log.output[0])
                self.assertIn('v0.5', log.output[0])

    def test_cwd_env_read_can_trigger_warning_on_its_own(self):
        with TemporaryDirectory() as directory, patch.object(legacy_env, '_warned', Event()):
            root = Path(directory).resolve()
            with patch('evolis.surfaces.cli.cli.Path.cwd', return_value=root), \
                    patch('evolis.surfaces.cli.cli.shutil.which', return_value='/fixture/hermes'), \
                    patch('evolis.surfaces.cli.cli._named_profile_root', return_value=root), \
                    patch('evolis.adapters.hermes.lifecycle.profile_drift', return_value=[]), \
                    patch('evolis.surfaces.cli.cli.launch_tui', return_value=0), \
                    patch.dict(os.environ, {'HERMES_PYTHON': ''}):
                with self.assertNoLogs(legacy_env.__name__, 'WARNING'):
                    self.assertEqual(main(['start']), 0)
                (root / '.env').touch()
                with self.assertLogs(legacy_env.__name__, 'WARNING') as log:
                    self.assertEqual(main(['start']), 0)
                    self.assertEqual(main(['start']), 0)
                self.assertEqual(len(log.records), 1)

    def test_platform_preview_flag_warns_without_affecting_dashboard_mode(self):
        for args in (['--profile-root', '/fixture', '--preview-profile-root', '/other'], ['--hooks-only']):
            with self.subTest(args=args), patch('evolis.surfaces.cli.cli.serve') as serve:
                with redirect_stderr(io.StringIO()) as stderr:
                    self.assertEqual(main(['dashboard', *args]), 0)
                    self.assertEqual(stderr.getvalue(), '')
                    self.assertEqual(main(['dashboard', *args, '--platform-preview']), 0)
                self.assertEqual(serve.call_args_list[0], serve.call_args_list[1])
                self.assertIn('--platform-preview is ignored and will be removed in v0.5', stderr.getvalue())

    def test_only_explicit_legacy_trajectory_response_is_deprecated(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / 'config.yaml').touch()
            for kwargs, prefix in (({'root': root}, ''), ({'data_root': root}, '/p/default')):
                with self.subTest(prefix=prefix), serving(**kwargs) as url:
                    route = prefix + '/trajectory'
                    with urlopen(url + route + '?view=legacy&page=2', timeout=5) as response:
                        self.assertEqual(response.status, 200)
                        self.assertRegex(response.headers['Deprecation'], r'^@[0-9]+$')
                        body = response.read().decode()
                        self.assertLess(body.index('Deprecated:'), body.index('Recorded Agent and Evolis events'))
                        self.assertIn('removed in v0.5', body)
                        self.assertIn(f'href="{route}" rel="noreferrer">Insights</a> instead.', body)
                        self.assertIn(f'href="{route}?view=legacy" rel="noreferrer">First page', body)
                    for target in (route, route + '?view=legacy&view=insights', prefix + '/requests'):
                        with urlopen(url + target, timeout=5) as response:
                            self.assertNotIn('Deprecation', response.headers)
                            self.assertNotIn(b'<strong>Deprecated:', response.read())
            with serving() as url:
                for target in ('/', '/requests'):
                    with urlopen(url + target, timeout=5) as response:
                        self.assertNotIn('Deprecation', response.headers)
                        self.assertIn(b'Events (0)', response.read())
