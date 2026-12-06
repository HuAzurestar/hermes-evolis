"""Startup binding and shutdown for the Profile-backed Dashboard."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from evolis.surfaces.dashboard.dashboard import DashboardServer


class DashboardSnapshotTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.config = self.root / 'evolis.yaml'
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_resolves_port_and_normalizes_localhost_without_dns(self):
        self.config.write_text('dashboard: {listen_host: localhost, listen_port: 0}\n', encoding='utf-8')
        with DashboardServer(None, self.root) as server:
            self.assertEqual(server.socket.getsockname(), ('127.0.0.1', server.server_port))
            self.assertGreater(server.server_port, 0)
            self.assertEqual(server.url, f'http://127.0.0.1:{server.server_port}')
        self.config.write_text('dashboard: {listen_port: 9999}\n', encoding='utf-8')
        with patch.dict(os.environ, {'EVOLIS_DASHBOARD_LISTEN_PORT': '0'}), DashboardServer(None, self.root) as server:
            self.assertEqual(server.socket.getsockname(), ('127.0.0.1', server.server_port))
        with patch.dict(os.environ, {'EVOLIS_DASHBOARD_LISTEN_PORT': '9999'}), DashboardServer(0, self.root) as server:
            self.assertEqual(server.socket.getsockname(), ('127.0.0.1', server.server_port))

    def test_wildcard_and_tailnet_modes_fail_before_binding(self):
        for text in (
            'dashboard: {listen_host: 0.0.0.0}\n',
            'dashboard: {listen_host: "::1"}\n',
            'dashboard: {exposure_mode: tailscale_serve, public_origin: https://demo.tailnet.ts.net:8443, '
            'allow_tailscale_users: [operator@example.com]}\n',
            'dashboard: {listen_host: 100.64.0.1, exposure_mode: tailscale_direct, '
            'public_origin: https://demo.tailnet.ts.net:8443, allow_tailscale_users: [operator@example.com]}\n',
        ):
            with self.subTest(text=text), patch.object(DashboardServer, 'server_bind') as bind:
                self.config.write_text(text, encoding='utf-8')
                with self.assertRaises(ValueError):
                    DashboardServer(0, self.root)
                bind.assert_not_called()

    def test_preview_and_hooks_keep_the_legacy_bind_and_ignore_profile_config(self):
        self.config.write_text('dashboard: {listen_host: 0.0.0.0}\n', encoding='utf-8')
        with DashboardServer(0, self.root, platform_preview=True) as preview, DashboardServer(0) as hooks:
            for server in (preview, hooks):
                self.assertEqual(server.socket.getsockname(), ('127.0.0.1', server.server_port))
                self.assertIsNone(server.config_status(self.root))

    def test_server_close_stops_config_store(self):
        with patch('evolis.surfaces.dashboard.dashboard_config.ConfigStore', autospec=True) as factory:
            from evolis.core.config.snapshot import load_snapshot

            store = factory.return_value
            store.pin.return_value = load_snapshot(self.root, cli={'dashboard': {'listen_port': 0}})
            with DashboardServer(0, self.root):
                store.start.assert_called_once_with()
            store.close.assert_called_once_with()
