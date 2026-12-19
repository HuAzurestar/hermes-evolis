"""Exercise the CLI installer boundary without invoking Git, uv or a live host."""

import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from packaging.version import Version

from evolis.adapters.hermes import updates
from evolis.surfaces.cli.cli import main


class UpdateCommandTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.out = stack.enter_context(redirect_stdout(StringIO()))
        self.err = stack.enter_context(redirect_stderr(StringIO()))
        self.release = updates.Release('0.4', 'a' * 40)
        self.releases = stack.enter_context(patch.object(updates, 'check_releases'))
        self.releases.return_value = {'stable': self.release}
        self.version = stack.enter_context(patch.object(updates, 'package_version', side_effect=['0.3', '0.4']))
        self.commit = stack.enter_context(patch.object(updates, 'installed_commit', side_effect=[None, 'a' * 40]))
        self.remote = stack.enter_context(patch.object(updates, 'remote_version', return_value=self.release.version))
        self.apply = stack.enter_context(patch.object(updates, 'apply_release', return_value=None))

    def test_verified_upgrade_reports_actual_versions_and_refresh_guidance(self):
        self.assertEqual(main(['update']), 0)
        self.remote.assert_called_once_with(self.release.commit)
        self.apply.assert_called_once_with(self.release)
        for value in ('0.3 -> 0.4', self.release.commit, 'evolis install --profile', 'reload-plugins', 'when idle'):
            self.assertIn(value, self.err.getvalue())

    def test_source_refused_before_any_network_request(self):
        self.assertEqual(main(['update'], source_dir=Path('src')), 1)
        self.assertIn('source checkout', self.err.getvalue())
        self.releases.assert_not_called()
        self.apply.assert_not_called()

    def test_read_only_check_never_installs_or_fetches_package(self):
        self.assertEqual(main(['update', '--check']), 0)
        self.assertIn('check only', self.out.getvalue())
        self.remote.assert_not_called()
        self.apply.assert_not_called()

    def test_no_release(self):
        self.releases.return_value = {}
        self.assertEqual(main(['update']), 1)
        self.assertIn('No published stable', self.err.getvalue())
        self.apply.assert_not_called()

    def test_matching_commit_and_version_no_op(self):
        self.commit.side_effect = [self.release.commit] * 2
        self.version.side_effect = ['0.4'] * 2
        self.assertEqual(main(['update']), 0)
        self.assertIn('Already installed', self.err.getvalue())
        self.remote.assert_not_called()
        self.apply.assert_not_called()

    def test_matching_commit_alone_is_not_success(self):
        self.commit.side_effect = [self.release.commit] * 2
        self.version.side_effect = ['0.3'] * 2
        self.assertEqual(main(['update']), 1)
        self.assertNotIn('Already installed', self.err.getvalue())
        self.apply.assert_not_called()

    def test_remote_package_must_match_fixed_tag(self):
        self.remote.return_value = Version('0.5')
        self.assertEqual(main(['update']), 1)
        self.assertIn('fixed tag', self.err.getvalue())
        self.apply.assert_not_called()

    def test_test_channel_requires_strict_upgrade(self):
        release = updates.Release('0.3.58.20261219010101.abc', 'b' * 40)
        self.releases.return_value = {'test': release}
        self.version.side_effect = [str(release.version)]
        self.assertEqual(main(['update', '--channel', 'test']), 1)
        self.releases.assert_called_once_with(include_test=True)
        self.apply.assert_not_called()

    def test_test_channel_uses_package_version_not_raw_tag(self):
        release = updates.Release('0.3.58.20261219010101.abc', 'a' * 40)
        self.releases.return_value = {'test': release}
        self.version.side_effect = ['0.3.58', str(release.version)]
        self.assertEqual(main(['update', '--channel', 'test']), 0)
        self.assertIn(f'0.3.58 -> {release.version}', self.err.getvalue())
        self.apply.assert_called_once_with(release)

    def test_explicit_channel_switch_warns_about_downgrade(self):
        preview = updates.Release('0.3.58', 'a' * 40)
        self.releases.return_value = {'preview': preview}
        self.remote.return_value = preview.version
        self.version.side_effect = ['0.4', '0.3.58']
        self.assertEqual(main(['update', '--channel', 'preview']), 0)
        self.assertIn('downgrade', self.err.getvalue())
        self.apply.assert_called_once_with(preview)

    def test_queued_windows_install_has_no_success_or_post_install_probe(self):
        self.apply.return_value = Path('pending.log')
        self.assertEqual(main(['update']), 0)
        self.assertIn('pending.log', self.err.getvalue())
        self.assertIn('evolis --version', self.err.getvalue())
        self.assertNotIn('CLI updated', self.err.getvalue())
        self.version.assert_called_once()
        self.commit.assert_called_once()

    def test_wrong_installed_version_fails_even_if_uv_returned_success(self):
        self.version.side_effect = ['0.3', '0.3.1']
        self.assertEqual(main(['update']), 1)
        self.assertIn('0.3.1 does not match 0.4', self.err.getvalue())
        self.assertNotIn('CLI updated', self.err.getvalue())

    def test_wrong_installed_commit_is_not_success(self):
        self.commit.side_effect = [None, 'b' * 40]
        self.assertEqual(main(['update']), 1)
        self.assertNotIn('CLI updated', self.err.getvalue())

    def test_unreadable_metadata_is_not_echoed(self):
        self.version.side_effect = ['0.3', 'malformed-private-value']
        self.assertEqual(main(['update']), 1)
        self.assertNotIn('malformed-private-value', self.err.getvalue())
        self.assertNotIn('CLI updated', self.err.getvalue())

    def test_unknown_current_version_refuses_install(self):
        self.version.side_effect = ['unknown']
        self.assertEqual(main(['update']), 1)
        self.apply.assert_not_called()

    def test_uv_guard_failure_propagates_without_success(self):
        self.apply.side_effect = updates.UpdateError('not a managed tool')
        self.assertEqual(main(['update']), 1)
        self.assertIn('not a managed tool', self.err.getvalue())
        self.assertNotIn('CLI updated', self.err.getvalue())

    def test_interrupt_does_not_retry_install(self):
        self.apply.side_effect = KeyboardInterrupt
        self.assertEqual(main(['update']), 130)
        self.apply.assert_called_once_with(self.release)
        self.assertNotIn('CLI updated', self.err.getvalue())
