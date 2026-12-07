"""Real process coverage for Profile daemon ownership and MCP forwarding."""

import json
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from evolis.contracts.rpc import MAX_FRAME_BYTES

_ROOT = Path(__file__).resolve().parents[1]
_STATUS_TOOL = 'evolis_daemon_status'


def _message(method, request_id=None, **params):
    body = {'jsonrpc': '2.0', 'method': method, 'params': params}
    if request_id is not None:
        body['id'] = request_id
    return json.dumps(body).encode('utf-8') + b'\n'


def _initialize():
    return _message('initialize', 'init', protocolVersion='2025-06-18', capabilities={},
                    clientInfo={'name': 'process-test', 'version': '1'})


@unittest.skipUnless(sys.platform in {'linux', 'darwin'}, 'Unix daemon requires Linux or macOS')
class DaemonProcessTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='ed-')
        self.addCleanup(directory.cleanup)
        self.profile = Path(directory.name).resolve() / 'p'
        self.profile.mkdir()
        self.endpoint = self.profile / 'evolis' / 'daemon' / 'rpc.sock'
        self.addCleanup(self._daemon, 'stop')

    def _argv(self, *args, profile=None):
        return [sys.executable, str(_ROOT / 'evolis.py'), *args, '--profile-root', str(profile or self.profile)]

    def _daemon(self, action, *, profile=None):
        return subprocess.run(self._argv('daemon', action, profile=profile), capture_output=True,
                              timeout=25, check=False)

    def _mcp(self, *messages, profile=None):
        result = subprocess.run(self._argv('mcp', profile=profile), input=b''.join(messages), capture_output=True,
                                timeout=15, check=False)
        self.assertEqual((result.returncode, result.stderr), (0, b''))
        return [json.loads(line) for line in result.stdout.splitlines()]

    def _expect_state(self, action, state, *, profile=None):
        result = self._daemon(action, profile=profile)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, f'{state}\n'.encode(), b''))

    def test_detached_lifecycle_is_idempotent_and_profile_scoped(self):
        self._expect_state('status', 'stopped')
        self._expect_state('stop', 'stopped')
        self.assertEqual(list(self.profile.iterdir()), [])
        with ThreadPoolExecutor(max_workers=2) as pool:
            starts = [pool.submit(self._daemon, 'start') for _ in range(2)]
            for start in starts:
                result = start.result()
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b'running\n', b''))
        original = self.endpoint.stat()
        self.assertTrue(stat.S_ISSOCK(original.st_mode))
        self.assertEqual(stat.S_IMODE(original.st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.endpoint.parent.stat().st_mode), 0o700)
        self._expect_state('start', 'running')
        self.assertEqual(self.endpoint.stat().st_ino, original.st_ino)
        other = self.profile.with_name('q')
        other.mkdir()
        self._expect_state('status', 'stopped', profile=other)
        self._expect_state('stop', 'stopped', profile=other)
        self._expect_state('status', 'running')
        self._expect_state('stop', 'stopped')
        self.assertFalse(self.endpoint.exists())
        self._expect_state('status', 'stopped')
        self._expect_state('start', 'running')

    def test_stale_or_foreign_endpoint_is_not_adopted_or_unlinked(self):
        self.endpoint.parent.mkdir(mode=0o700, parents=True)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.bind(str(self.endpoint))
        before = self.endpoint.stat()
        self.assertEqual(self._daemon('status').stdout, b'unavailable\n')
        for action in ('start', 'stop'):
            result = self._daemon(action)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(self.endpoint.stat().st_ino, before.st_ino)
        self.endpoint.unlink()

    def test_start_preserves_owner_lock_when_standard_descriptors_are_closed(self):
        script = (
            'import os, sys; from pathlib import Path; '
            'from evolis.surfaces.daemon.lifecycle import start_daemon; '
            'os.close(0); os.close(1); start_daemon(Path(sys.argv[1]))'
        )
        result = subprocess.run([sys.executable, '-c', script, str(self.profile)],
                                capture_output=True, timeout=25, check=False)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self._expect_state('status', 'running')
        self._expect_state('stop', 'stopped')
        self.assertFalse(self.endpoint.exists())

    def test_mcp_discovers_and_calls_production_daemon(self):
        self._expect_state('start', 'running')
        sentinel = 'MUST_NOT_ECHO_ARGUMENT'
        initialize, catalog, tool, invalid, denied, forged, pong = self._mcp(
            _initialize(), _message('notifications/initialized'), _message('tools/list', 2),
            _message('tools/call', 'tool call id', name=_STATUS_TOOL),
            _message('tools/call', 4, name=_STATUS_TOOL, arguments={'unexpected': sentinel}),
            _message('tools/call', 5, name='evolis_checkout', arguments={}),
            _message('tools/call', 6, name=_STATUS_TOOL, context={'session_id': sentinel}),
            _message('ping', 7),
        )
        self.assertEqual(initialize['id'], 'init')
        self.assertEqual(initialize['result']['protocolVersion'], '2025-06-18')
        self.assertEqual(initialize['result']['capabilities'], {'tools': {}})
        self.assertEqual(catalog['id'], 2)
        [spec] = catalog['result']['tools']
        self.assertEqual(spec['name'], _STATUS_TOOL)
        self.assertEqual(spec['inputSchema'], {'type': 'object', 'properties': {}, 'additionalProperties': False})
        self.assertEqual(tool['id'], 'tool call id')
        [content] = tool['result']['content']
        self.assertEqual(content['type'], 'text')
        self.assertEqual(json.loads(content['text']), {'status': 'ready', 'rpc_version': 1})
        self.assertEqual(invalid['error']['code'], -32602)
        self.assertEqual(denied['error']['code'], -32004)
        self.assertEqual(forged['error']['code'], -32602)
        self.assertNotIn(sentinel, json.dumps([invalid, forged]))
        self.assertEqual(pong, {'jsonrpc': '2.0', 'id': 7, 'result': {}})

    def test_mcp_is_bounded_and_fails_closed_without_daemon(self):
        preinit, _, oversized, duplicate, unavailable, call_unavailable = self._mcp(
            _message('tools/list', 0), _initialize(), _message('notifications/initialized'),
            b'x' * (MAX_FRAME_BYTES + 1) + b'\n', b'{"id":1,"id":2}\n',
            _message('tools/list', 2), _message('tools/call', 3, name=_STATUS_TOOL),
        )
        self.assertEqual(preinit['error']['code'], -32002)
        for response in (oversized, duplicate):
            self.assertIsNone(response['id'])
            self.assertEqual(response['error']['code'], -32700)
        for response in (unavailable, call_unavailable):
            self.assertEqual(response['error']['code'], -32003)
        self.assertEqual(list(self.profile.iterdir()), [])
