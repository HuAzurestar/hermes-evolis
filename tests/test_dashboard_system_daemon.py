"""Read-only System samples on disposable Profile directories and real sockets."""

import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch

import test_dashboard_discovery as discovery

from evolis.contracts.dashboard import SystemPanel
from evolis.contracts.rpc import PROTOCOL_VERSION, ProtocolError, ToolProxyResult
from evolis.surfaces.dashboard.dashboard import DashboardServer
from evolis.surfaces.dashboard.dashboard_config import DashboardConfigStatus
from evolis.surfaces.dashboard_api import read_system

_UNIX = sys.platform in {'linux', 'darwin'}
if _UNIX:
    import fcntl

    from evolis.surfaces.daemon import lifecycle

_VERSION = '0.3.62.post20261221001234+gabc'
_READY = {'status': 'ready', 'rpc_version': PROTOCOL_VERSION}
_LIVE = {**_READY, 'pid': 42, 'version': _VERSION}


def equal(actual, expected):
    if actual != expected:
        raise AssertionError(f'{actual!r} != {expected!r}')


@skipUnless(_UNIX, 'Unix daemon')
class SystemSampleTests(TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()
        self.views = SimpleNamespace(profile='demo', queries=SimpleNamespace(root=self.root), integrations_enabled=True)
        self.dashboard = SimpleNamespace(running_version=_VERSION, server_port=8123)
        self.path = lifecycle.socket_path(self.root)
        self.owner = self.path.parent / 'owner.lock'

    def panel(self):
        return read_system.system(self.views, self.dashboard)

    def hold(self, marker=b'R'):
        self.path.parent.mkdir(mode=0o700, parents=True)
        owner = self.owner.open('x+b')
        self.addCleanup(owner.close)
        self.owner.chmod(0o600)
        owner.write(marker)
        owner.flush()
        fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return owner

    def check_panel(self, state, health, version=None):
        panel = self.panel()
        equal(panel.health, health)
        equal(panel.model_dump()['daemon'], {'state': state, 'version': version})
        equal(panel.version, _VERSION)
        equal('PRIVATE' in panel.model_dump_json(), False)
        equal(str(self.root) in panel.model_dump_json(), False)

    def test_preview_never_imports_or_probes_lifecycle(self):
        self.views.integrations_enabled = False
        with patch.object(read_system, 'import_module') as load:
            panel = self.panel()
        load.assert_not_called()
        equal((panel.access_mode, panel.daemon, panel.health), ('read_only_preview', None, 'unavailable'))
        equal(panel.ports, [])
        equal(panel.hook_events_buffered, None)

    def test_absent_and_stale_are_distinct_and_do_not_trigger_repair(self):
        with patch.object(lifecycle, 'LocalRPCClient') as client:
            self.check_panel('stopped', 'degraded')
            equal(list(self.root.iterdir()), [])
            self.path.parent.mkdir(mode=0o700, parents=True)
            self.path.write_bytes(b'PRIVATE')
            self.check_panel('unavailable', 'unavailable')
            equal(self.path.read_bytes(), b'PRIVATE')
            equal(self.owner.exists(), False)
            self.owner.symlink_to(self.path)
            self.check_panel('unavailable', 'unavailable')
            equal(self.owner.is_symlink(), True)
            self.path.parent.chmod(0o755)
            self.check_panel('unavailable', 'unavailable')
        client.assert_not_called()

    def test_not_ready_and_missing_socket_do_not_probe(self):
        self.hold(b'S')
        with patch.object(lifecycle, 'LocalRPCClient') as client:
            self.check_panel('unavailable', 'unavailable')
            self.owner.write_bytes(b'R')
            self.check_panel('unavailable', 'unavailable')
        client.assert_not_called()

    def test_live_version_mismatch_legacy_and_config_errors(self):
        self.hold()
        self.path.touch()
        with patch.object(lifecycle, 'LocalRPCClient') as client:
            rpc = client.return_value.call_tool
            rpc.return_value = ToolProxyResult(output=_LIVE)
            self.check_panel('running', 'ok', _VERSION)
            client.assert_called_once_with(self.path, timeout=0.25)
            rpc.assert_called_once()
            params = rpc.call_args.args[0]
            equal((params.name, params.arguments), ('evolis_daemon_status', {}))
            config = DashboardConfigStatus(1, 'invalid_config', True)
            with patch.object(read_system, 'config_status', return_value=config):
                self.check_panel('running', 'degraded', _VERSION)
                equal(self.panel().restart_required, True)
            rpc.return_value = ToolProxyResult(output={**_LIVE, 'version': '0.3.61'})
            self.check_panel('running', 'degraded', '0.3.61')
            rpc.return_value = ToolProxyResult(output=_READY)
            self.check_panel('running', 'degraded')
            for value in ('unknown', None, '1.2.3+PRIVATE', 'PRIVATE/path', 42, '1' * 1000):
                with self.subTest(version=value):
                    rpc.return_value = ToolProxyResult(output={**_LIVE, 'version': value})
                    self.check_panel('running', 'degraded')

    def test_invalid_pid_protocol_and_rpc_failure_are_not_health(self):
        self.hold()
        self.path.touch()
        with patch.object(lifecycle, 'LocalRPCClient') as client:
            rpc = client.return_value.call_tool
            for reply in (None, 'PRIVATE', {**_LIVE, 'status': 'failed'}, {**_LIVE, 'rpc_version': True},
                          {**_LIVE, 'rpc_version': 2}, {**_READY, 'version': _VERSION},
                          *({**_LIVE, 'pid': p} for p in (True, '42', 0, -1, 2**31))):
                with self.subTest(reply=reply):
                    rpc.return_value = ToolProxyResult(output=reply)
                    self.check_panel('unavailable', 'unavailable')
            for error in (ProtocolError(-32003), TimeoutError('PRIVATE'), PermissionError('PRIVATE')):
                rpc.side_effect = error
                self.check_panel('unavailable', 'unavailable')
        with patch.object(read_system, 'import_module', side_effect=ImportError('PRIVATE')):
            self.check_panel('unavailable', 'unavailable')

    def test_socket_replacement_during_rpc_discards_response(self):
        self.hold()
        self.path.touch()

        def replace_socket(_params):
            self.path.rename(self.path.with_suffix('.old'))
            self.path.touch()
            return ToolProxyResult(output=_LIVE)

        with patch.object(lifecycle.LocalRPCClient, 'call_tool', side_effect=replace_socket):
            self.check_panel('unavailable', 'unavailable')

    def test_owner_exit_during_rpc_discards_response(self):
        owner = self.hold()
        self.path.touch()

        def lose_owner(_params):
            owner.close()
            return ToolProxyResult(output=_LIVE)

        with patch.object(lifecycle.LocalRPCClient, 'call_tool', side_effect=lose_owner):
            self.check_panel('unavailable', 'unavailable')


@skipUnless(_UNIX, 'Unix daemon')
class SystemListenerTests(discovery.DashboardHTTPCase):
    def setUp(self):
        self.root = Path(self.enter_tempdir()).resolve()
        other = self.root / 'profiles' / 'other'
        other.mkdir(parents=True)
        (other / 'config.yaml').write_text('{}')
        self.server = self.start(DashboardServer(0, data_root=self.root))

    def read_panel(self, profile='default'):
        with (patch.object(lifecycle, 'start_daemon') as start, patch.object(lifecycle, 'stop_daemon') as stop,
              patch.object(os, 'kill') as signal, patch.object(os, 'pwrite') as write,
              patch.object(os, 'posix_spawn') as spawn):
            status, _, body = self.get(f'/api/v1/profiles/{profile}/system')
        for operation in (start, stop, signal, write, spawn):
            operation.assert_not_called()
        equal(status, 200)
        panel = SystemPanel.model_validate_json(body, strict=True)
        equal(panel.profile, profile)
        equal(panel.model_dump(mode='json'), json.loads(body))
        equal(str(self.root) in panel.model_dump_json(), False)
        return panel.health, json.loads(body)['daemon']

    def test_system_tracks_only_selected_worker_without_lifecycle_writes(self):
        stopped = ('degraded', {'state': 'stopped', 'version': None})
        equal(self.read_panel(), stopped)
        endpoint = lifecycle.socket_path(self.root)
        equal(endpoint.parent.exists(), False)
        # Explicit fixture setup and teardown, never part of the HTTP request.
        equal(lifecycle.start_daemon(self.root), 'running')
        try:
            sample = lifecycle.daemon_sample(self.root)
            if sample.pid is None or sample.pid <= 0 or sample.pid == os.getpid():
                self.fail('Expected the live worker PID, not the Dashboard PID')
            equal(sample.version, self.server.running_version)
            lock = endpoint.with_name('owner.lock')
            before = lock.read_bytes(), lock.stat().st_mtime_ns, endpoint.stat().st_ino
            equal(self.read_panel(), ('ok', {'state': 'running', 'version': sample.version}))
            equal(self.read_panel('other'), stopped)
            equal(lifecycle.daemon_sample(self.root), sample)
            equal((lock.read_bytes(), lock.stat().st_mtime_ns, endpoint.stat().st_ino), before)
        finally:
            lifecycle.stop_daemon(self.root)
        equal(self.read_panel(), stopped)
        equal(endpoint.exists(), False)
