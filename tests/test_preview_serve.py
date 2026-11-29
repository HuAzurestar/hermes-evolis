import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from evolis.preview_serve import ensure_fixture_root, load_preview_config, tailscale_mapping


class PreviewServeTests(unittest.TestCase):
    origin = 'https://qa.example.ts.net:8443'
    status = {'BackendState': 'Running', 'Self': {'DNSName': 'qa.example.ts.net.'}}
    mount = '/preview/qa'

    def test_refuses_existing_foreground_listener_without_editing_config(self):
        config = {'Foreground': {'other': {'TCP': {'8443': {'HTTPS': True}}}}}
        with patch('evolis.preview_serve._json', side_effect=[self.status, config]), \
                patch('evolis.preview_serve.subprocess.Popen') as start:
            with self.assertRaisesRegex(ValueError, 'already has a mapping'):
                with tailscale_mapping(self.origin, self.mount, '/fixture/http.sock'):
                    self.fail('occupied port opened')
            start.assert_not_called()

    def test_cleans_only_its_foreground_process_if_preview_raises(self):
        authority = 'qa.example.ts.net:8443'
        target = 'unix:/fixture/http.sock'
        config = {'Foreground': {'ours': {'Web': {authority: {'Handlers': {self.mount: {'Proxy': target}}}}}}}
        process = MagicMock()
        process.poll.return_value = None
        with patch('evolis.preview_serve._json', side_effect=[self.status, {}, config]), \
                patch('evolis.preview_serve.subprocess.Popen') as start:
            start.return_value.__enter__.return_value = process
            with self.assertRaisesRegex(RuntimeError, 'stop here'):
                with tailscale_mapping(self.origin, self.mount, '/fixture/http.sock'):
                    raise RuntimeError('stop here')
            self.assertEqual(start.call_args.args[0], ['tailscale', 'serve', '--https=8443', '--set-path', self.mount, target])
            process.terminate.assert_called_once_with()
            process.wait.assert_called_once_with(timeout=5)

    def test_isolation_refuses_production_directory_and_symlink(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            prod = home / 'prod'
            prod.mkdir()
            fixture = home / 'fixture'
            fixture.mkdir()
            with self.assertRaisesRegex(ValueError, 'outside'):
                ensure_fixture_root(prod, prod)
            self.assertEqual(ensure_fixture_root(fixture, prod), fixture.resolve())
            (fixture / 'runs').symlink_to(prod)
            with self.assertRaisesRegex(ValueError, 'symbolic links'):
                ensure_fixture_root(fixture, prod)

    def test_config_rejects_unknown_or_mistyped_options(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'preview.json'
            for payload in ({'tailscale_serve': 'true'}, {'allow_tailscale_users': 'user'}, {'funnel': True}):
                path.write_text(json.dumps(payload), encoding='utf-8')
                with self.assertRaises(ValueError):
                    load_preview_config(path)
