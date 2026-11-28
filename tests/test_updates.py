import contextlib
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from evolis.cli import main
from evolis.lifecycle import Installation, OWNER, inherit_model, lifecycle
from evolis.updates import REPOSITORY, Release, UpdateError, apply_release, check_releases, releases


class UpdateTests(unittest.TestCase):
    def test_fixed_tags_numeric_order_and_annotated_tag(self):
        tags = {'0.2': 'a', '0.10': 'b', '0.10^{}': 'c', '0.10.9': 'd', '0.10.10': 'e',
                '0.10.20261128013248.4b1': 'f', 'latest': 'a', 'preview': 'a'}
        listing = '\n'.join(f'{ch*40}\trefs/tags/{tag}' for tag, ch in tags.items())
        self.assertEqual(releases(listing), {'stable': Release('0.10', 'c'*40),
                                            'preview': Release('0.10.10', 'e'*40)})

    def test_opt_in_requires_actual_newer_develop_comparison_and_pinned_test_version(self):
        listing = '\n'.join(f'{ch*40}\t{ref}' for ch, ref in (
            ('a', 'refs/heads/develop'), ('b', 'refs/tags/0.2.20261128013248.4b1'),
            ('c', 'refs/tags/0.3.20261128013248.4b1'), ('d', 'refs/tags/0.3.20261128013248.4b1^{}'),
            ('e', 'refs/tags/0.3.20261428013248.4b1'), ('f', 'refs/tags/0.2.2'),
        ))
        from packaging.version import Version
        valid = Release('0.3.20261128013248.4b1', 'd' * 40)
        with patch('evolis.updates._git', return_value=listing), \
                patch('evolis.updates.remote_version', side_effect=[Version('0.2.2'), valid.version]) as read:
            self.assertNotIn('test', check_releases())
            read.assert_not_called()
            self.assertEqual(check_releases(include_test=True)['test'], valid)
            self.assertEqual([call.args[0] for call in read.call_args_list], ['a' * 40, 'd' * 40])
        self.assertNotIn('test', releases(listing, develop_version=str(valid.version)))
        self.assertNotIn('test', releases(listing, develop_version='0.3.1'))
        with patch('evolis.updates._git', return_value=listing), \
                patch('evolis.updates.remote_version', return_value=Version('0.2.2')):
            with self.assertRaisesRegex(UpdateError, 'does not match'):
                check_releases(include_test=True)
        with patch('evolis.updates._git', return_value=listing.split('\n', 1)[1]):
            with self.assertRaisesRegex(UpdateError, 'current develop'):
                check_releases(include_test=True)

    def test_batch_hot_test_stays_between_develop_and_its_next_preview(self):
        tag = '0.2.2.20261128013248.4b1'
        release = Release(tag, 'd' * 40)
        legacy = Release('0.2.20261128013248.4b1', 'e' * 40)
        listing = f'{release.commit}\trefs/tags/{tag}\n{legacy.commit}\trefs/tags/{legacy.tag}'
        self.assertEqual(str(legacy.version), '0.2.dev20261128013248+g4b1')
        self.assertEqual(str(release.version), '0.2.2.post20261128013248+g4b1')
        self.assertEqual(releases(listing), {})
        self.assertEqual(releases(listing, develop_version='0.2.2'), {'test': release})
        self.assertEqual(releases(listing, develop_version=str(release.version)), {})
        self.assertEqual(releases(listing, develop_version='0.2.3'), {})

    def test_version_and_check_require_no_hermes_and_do_not_install(self):
        with patch('evolis.updates.package_version', return_value='9.8.7'), contextlib.redirect_stdout(io.StringIO()) as out:
            with self.assertRaises(SystemExit) as exc:
                main(['--version'])
            self.assertEqual(exc.exception.code, 0)
            self.assertEqual(out.getvalue().strip(), 'evolis 9.8.7')
        with patch('evolis.updates.check_releases', return_value={'preview': Release('0.10.10', 'e'*40)}), \
                patch('evolis.updates.apply_release') as install, contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(['update', '--channel', 'preview', '--check']), 0)
            self.assertIn('0.10.10', out.getvalue())
            install.assert_not_called()

    def test_reinstall_only_the_active_uv_tool_at_the_pinned_commit(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            release = Release('0.10', 'c'*40)
            with patch('evolis.updates.shutil.which', return_value='uv'), \
                    patch('evolis.updates.subprocess.run') as command, \
                    patch('evolis.updates.windows_install', return_value=root / 'result.log') as windows, \
                    patch('evolis.updates.installed_commit', return_value=release.commit):
                command.return_value.stdout = str(root)
                with self.assertRaisesRegex(UpdateError, 'not running from'):
                    apply_release(release)
                self.assertEqual(command.call_count, 1)
                with patch('evolis.updates.sys.prefix', str(root / 'hermes-evolis')):
                    result = apply_release(release)
                source = f'git+{REPOSITORY}@{release.commit}'
                if os.name == 'nt':
                    windows.assert_called_once_with('uv', source, (root / 'hermes-evolis').resolve(), release.commit)
                    self.assertEqual(result, root / 'result.log')
                else:
                    self.assertEqual(command.call_args.args[0], ['uv', 'tool', 'install', '--reinstall', source])
                    self.assertIsNone(result)

    def test_model_is_explicit_non_secret_and_does_not_replace_existing_selection(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            default = root / 'config.yaml'
            config = b'model:\n  default: model-x\n  provider: provider-x\n  api_key: fixture-only\n  base_url: fixture-only\n'
            default.write_bytes(config)
            target = Installation(root, Path(sys.executable), 'update-test')
            target.home.mkdir(parents=True)
            target.marker.write_bytes(OWNER)
            target.config.write_bytes(b'{}\n')
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(lifecycle('install', target), 0)
                self.assertNotIn('model', target.read_config()[1])
                self.assertEqual(inherit_model(target), 0)
                self.assertEqual(target.read_config()[1]['model'], {'default': 'model-x', 'provider': 'provider-x'})
                before = target.config.read_bytes()
                default.write_bytes(config.replace(b'model-x', b'other-model'))
                self.assertEqual(inherit_model(target), 0)
                self.assertEqual(target.config.read_bytes(), before)
                target.marker.unlink()
                self.assertEqual(inherit_model(target), 1)
                self.assertEqual(target.config.read_bytes(), before)
            self.assertNotIn(b'fixture-only', before)
            self.assertEqual(default.read_bytes(), config.replace(b'model-x', b'other-model'))
