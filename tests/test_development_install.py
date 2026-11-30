import contextlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from ruamel.yaml import YAML

import evolis.lifecycle as installer


# Exact plugin.yaml blob from 0.2.20261127134645.eba (340e83597e1c).
RELEASE_MANIFEST = (
    b'name: evolis\nversion: 0.1.0\ndescription: Evolis workflow integration\n'
    b'provides_hooks:\n  - pre_llm_call\n  - post_llm_call\n'
    b'  - pre_tool_call\n  - post_tool_call\n'
)


class DevelopmentInstallTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.target = installer.Installation(self.root, Path(sys.executable), 'development-fixture')
        self.target.home.mkdir(parents=True)
        self.target.marker.write_bytes(b'{"owner":"hermes-evolis","schema":1}\n')
        self.target.config.write_bytes(b'{}\n')

    def invoke(self, command):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            status = installer.lifecycle(command, self.target)
        return status, stdout.getvalue()

    def config(self):
        return YAML(typ='safe').load(self.target.config.read_text(encoding='utf-8'))

    def snapshot(self):
        return {p.relative_to(self.root): p.read_bytes() if p.is_file() else None
                for p in self.root.rglob('*')}

    def test_ink_uses_cli_selection_not_legacy_toolsets(self):
        self.target.config.write_bytes(b'toolsets: [hermes-cli]\n')
        self.assertEqual(self.invoke('install')[0], 0)
        cfg = self.config()
        self.assertEqual(cfg.get('platform_toolsets'), {'cli': ['hermes-cli', 'evolis']})
        self.assertEqual(cfg['toolsets'], ['hermes-cli'])
        self.assertEqual(cfg['plugins']['enabled'], ['evolis'])
        self.assertIs(cfg['plugins']['entries']['evolis']['allow_gateway_injection'], True)
        self.assertEqual(self.invoke('doctor')[0], 0)
        before = self.snapshot()
        self.assertEqual(self.invoke('install')[0], 0)
        self.assertEqual(self.snapshot(), before)

    def test_repairs_only_cli_selection_on_an_already_enabled_install(self):
        self.assertEqual(self.invoke('install')[0], 0)
        self.target.config.write_bytes(
            b'# keep me\nplatform_toolsets:\n  cli: [file, no_mcp]\n  telegram: [web]\n'
            b'plugins:\n  enabled: [other, evolis]\n'
            b'  entries: {evolis: {allow_gateway_injection: true, custom: keep}}\n'
            b'agent: {disabled_toolsets: [terminal]}\n'
        )
        before = self.snapshot()
        code, output = self.invoke('doctor')
        self.assertEqual(code, 1)
        self.assertIn('platform_toolsets.cli', output)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.invoke('install')[0], 0)
        cfg = self.config()
        self.assertEqual(cfg['platform_toolsets'], {'cli': ['file', 'no_mcp', 'evolis'], 'telegram': ['web']})
        self.assertEqual(cfg['agent']['disabled_toolsets'], ['terminal'])
        self.assertEqual(cfg['plugins']['enabled'], ['other', 'evolis'])
        self.assertIn(b'# keep me', self.target.config.read_bytes())
        self.assertEqual(self.invoke('uninstall')[0], 0)
        cfg = self.config()
        self.assertEqual(cfg['platform_toolsets'], {'cli': ['file', 'no_mcp'], 'telegram': ['web']})
        self.assertEqual(cfg['plugins']['enabled'], ['other'])
        self.assertEqual(cfg['plugins']['entries']['evolis'], {'custom': 'keep'})

    def test_explicit_empty_cli_selection_stays_narrow(self):
        self.target.config.write_bytes(b'platform_toolsets: {cli: []}\n')
        self.assertEqual(self.invoke('install')[0], 0)
        self.assertEqual(self.config()['platform_toolsets']['cli'], ['evolis'])
        self.assertEqual(self.invoke('uninstall')[0], 0)
        self.assertEqual(self.config()['platform_toolsets']['cli'], [])

    def test_legacy_list_literal_retains_its_selection(self):
        self.target.config.write_bytes(b'platform_toolsets:\n  cli: \'["terminal", "no_mcp"]\'\n')
        self.assertEqual(self.invoke('install')[0], 0)
        self.assertEqual(self.config()['platform_toolsets']['cli'], ['terminal', 'no_mcp', 'evolis'])

    def test_opt_outs_and_invalid_config_block_all_install_writes(self):
        for config, diagnostic in (
            (b'agent: {disabled_toolsets: [evolis]}\n', 'agent.disabled_toolsets'),
            (b'agent:\n  disabled_toolsets: \'["evolis"]\'\n', 'agent.disabled_toolsets'),
            (b'plugins: {enabled: [evolis]}\nknown_plugin_toolsets: {cli: [evolis]}\n'
             b'platform_toolsets: {cli: [file]}\n', 'known_plugin_toolsets.cli'),
            (b'platform_toolsets: [file]\n', 'platform_toolsets'),
            (b'platform_toolsets: {cli: file}\n', 'platform_toolsets.cli'),
        ):
            with self.subTest(config=config):
                self.target.config.write_bytes(config)
                before = self.snapshot()
                for command in ('doctor', 'install'):
                    code, output = self.invoke(command)
                    self.assertEqual(code, 1)
                    self.assertIn(diagnostic, output)
                    self.assertEqual(self.snapshot(), before)

    def test_current_payload_accepts_exact_opposite_checkout_without_rewriting(self):
        self.assertEqual(self.invoke('install')[0], 0)
        manifest = self.target.plugin / 'plugin.yaml'
        lf = manifest.read_bytes().replace(b'\r\n', b'\n')
        crlf = lf.replace(b'\n', b'\r\n')
        alternate = lf if manifest.read_bytes() == crlf else crlf
        manifest.write_bytes(alternate)
        before = self.snapshot()
        self.assertEqual(self.invoke('doctor')[0], 0)
        self.assertEqual(self.invoke('install')[0], 0)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.invoke('uninstall')[0], 0)
        self.assertFalse(manifest.exists())

    def test_release_crlf_is_upgradable_but_altered_bytes_are_foreign(self):
        self.assertEqual(self.invoke('install')[0], 0)
        # The pinned release predates receipts.
        receipt = self.target.plugin / installer.PLUGIN_RECEIPT
        receipt.unlink()
        manifest = self.target.plugin / 'plugin.yaml'
        old = RELEASE_MANIFEST.replace(b'\n', b'\r\n')
        new = RELEASE_MANIFEST + b'# newer manifest\n'
        # This file did not change after the pinned release. Supply a newer packaged
        # version at the resource boundary to exercise the actual legacy upgrade path.
        actual_payload = installer.payload_bytes
        with patch('evolis.lifecycle_payload.payload_bytes', side_effect=lambda name: (
            new if name == 'plugin.yaml' else actual_payload(name)
        )):
            for foreign in (old.replace(b'\r\n', b'\n', 1), old.replace(b'\r\n', b'\r', 1),
                            old.replace(b'version: 0.1.0', b'version: 0.1.1'), b'\xef\xbb\xbf' + old):
                with self.subTest(foreign=foreign):
                    manifest.write_bytes(foreign)
                    before = self.snapshot()
                    for command in ('doctor', 'install', 'uninstall'):
                        code, output = self.invoke(command)
                        self.assertEqual(code, 1)
                        self.assertIn('modified or foreign plugin file', output)
                        self.assertEqual(self.snapshot(), before)
            manifest.write_bytes(old)
            code, output = self.invoke('doctor')
            self.assertEqual(code, 1)
            self.assertIn('plugin.yaml (upgrade required)', output)
            self.assertEqual(manifest.read_bytes(), old)
            self.assertEqual(self.invoke('install')[0], 0)
            self.assertEqual(manifest.read_bytes(), new)
            manifest.write_bytes(old)
            receipt.unlink()
            self.assertEqual(self.invoke('uninstall')[0], 0)
            self.assertFalse(manifest.exists())
