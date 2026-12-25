"""Real process coverage for Profile daemon ownership and MCP forwarding."""

import asyncio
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
_REGISTERED = {
    'evolis_ask', 'evolis_await_tool', 'evolis_checkout', 'evolis_issue_search', 'evolis_list', 'evolis_logout',
    'evolis_multica_read', 'evolis_multica_review_await', 'evolis_record_evidence', 'evolis_run', 'evolis_task_tool',
}
_SESSION = '12345678-1234-4234-8234-123456789abc'


def equal(actual, expected):
    if actual != expected:
        raise AssertionError(f'{actual!r} != {expected!r}')


async def _launch(argv, data, timeout):
    child = await asyncio.create_subprocess_exec(
        *argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        output, error = await asyncio.wait_for(child.communicate(data), timeout)
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()
    return subprocess.CompletedProcess(argv, await child.wait(), output, error)


def _run(argv, data=b'', timeout=25):
    return asyncio.run(_launch(argv, data, timeout))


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
        return _run(self._argv('daemon', action, profile=profile))

    def _mcp(self, *messages, profile=None):
        result = _run(self._argv('mcp', profile=profile), b''.join(messages), timeout=15)
        equal((result.returncode, result.stderr), (0, b''))
        return [json.loads(line) for line in result.stdout.splitlines()]

    def _expect_state(self, action, state, *, profile=None):
        result = self._daemon(action, profile=profile)
        equal((result.returncode, result.stdout, result.stderr), (0, f'{state}\n'.encode(), b''))

    def test_detached_lifecycle_is_idempotent_and_profile_scoped(self):
        self._expect_state('status', 'stopped')
        self._expect_state('stop', 'stopped')
        equal(list(self.profile.iterdir()), [])
        with ThreadPoolExecutor(max_workers=2) as pool:
            starts = [pool.submit(self._daemon, 'start') for _ in range(2)]
            for start in starts:
                result = start.result()
                equal((result.returncode, result.stdout, result.stderr), (0, b'running\n', b''))
        original = self.endpoint.stat()
        equal(stat.S_ISSOCK(original.st_mode), True)
        equal(stat.S_IMODE(original.st_mode), 0o600)
        equal(stat.S_IMODE(self.endpoint.parent.stat().st_mode), 0o700)
        self._expect_state('start', 'running')
        equal(self.endpoint.stat().st_ino, original.st_ino)
        other = self.profile.with_name('q')
        other.mkdir()
        self._expect_state('status', 'stopped', profile=other)
        self._expect_state('stop', 'stopped', profile=other)
        self._expect_state('status', 'running')
        self._expect_state('stop', 'stopped')
        equal(self.endpoint.exists(), False)
        self._expect_state('status', 'stopped')
        self._expect_state('start', 'running')

    def test_stale_or_foreign_endpoint_is_not_adopted_or_unlinked(self):
        self.endpoint.parent.mkdir(mode=0o700, parents=True)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.bind(str(self.endpoint))
        before = self.endpoint.stat()
        equal(self._daemon('status').stdout, b'unavailable\n')
        for action in ('start', 'stop'):
            result = self._daemon(action)
            equal(result.returncode, 1)
            equal(self.endpoint.stat().st_ino, before.st_ino)
        self.endpoint.unlink()

    def test_start_preserves_owner_lock_when_standard_descriptors_are_closed(self):
        script = (
            'import os, sys; from pathlib import Path; '
            'from evolis.surfaces.daemon.lifecycle import start_daemon; '
            'os.close(0); os.close(1); start_daemon(Path(sys.argv[1]))'
        )
        result = _run([sys.executable, '-c', script, str(self.profile)])
        equal((result.returncode, result.stderr), (0, b''))
        self._expect_state('status', 'running')
        self._expect_state('stop', 'stopped')
        equal(self.endpoint.exists(), False)

    def test_mcp_discovers_and_calls_production_daemon(self):
        if sys.platform != 'darwin':
            self._expect_state('start', 'running')
        sentinel = 'MUST_NOT_ECHO_ARGUMENT'
        initialize, catalog, tool, invalid, denied, forged, pong, listing, private = self._mcp(
            _initialize(), _message('notifications/initialized'), _message('tools/list', 2),
            _message('tools/call', 'tool call id', name=_STATUS_TOOL),
            _message('tools/call', 4, name=_STATUS_TOOL, arguments={'unexpected': sentinel}),
            _message('tools/call', 5, name='evolis_checkout', arguments={}),
            _message('tools/call', 6, name=_STATUS_TOOL, context={'session_id': sentinel}),
            _message('ping', 7),
            _message('tools/call', 8, name='evolis_list', arguments={'instance': 'workflow_run'}),
            _message('host.forward', 9, capability=sentinel),
        )
        equal(initialize['id'], 'init')
        equal(initialize['result']['protocolVersion'], '2025-06-18')
        equal(initialize['result']['capabilities'], {'tools': {}})
        equal(catalog['id'], 2)
        spec, *registered = catalog['result']['tools']
        equal(sorted(tool['name'] for tool in registered), sorted(_REGISTERED))
        for tool_spec in registered:
            equal(tool_spec['inputSchema']['type'], 'object')
        equal(spec['name'], _STATUS_TOOL)
        equal(spec['inputSchema'], {'type': 'object', 'properties': {}, 'additionalProperties': False})
        equal(tool['id'], 'tool call id')
        [content] = tool['result']['content']
        equal(content['type'], 'text')
        equal(json.loads(content['text']), {'status': 'ready', 'rpc_version': 1})
        equal(invalid['error']['code'], -32602)
        equal(denied['error']['code'], -32004)
        equal(forged['error']['code'], -32602)
        equal(json.loads(listing['result']['content'][0]['text']), {'runs': []})
        equal(private['error']['code'], -32601)
        equal(sentinel in json.dumps([invalid, forged, private]), False)
        equal(pong, {'jsonrpc': '2.0', 'id': 7, 'result': {}})

    def test_mcp_does_not_start_on_malformed_or_local_messages(self):
        preinit, _, oversized, duplicate, invalid = self._mcp(
            _message('tools/list', 0), _initialize(), _message('notifications/initialized'),
            b'x' * (MAX_FRAME_BYTES + 1) + b'\n', b'{"id":1,"id":2}\n',
            _message('tools/call', 3, name=_STATUS_TOOL, context={}),
        )
        equal(preinit['error']['code'], -32002)
        for response in (oversized, duplicate):
            equal(response['id'], None)
            equal(response['error']['code'], -32700)
        equal(invalid['error']['code'], -32602)
        equal(list(self.profile.iterdir()), [])

    def test_mcp_fails_closed_with_unavailable_daemon(self):
        self.endpoint.parent.mkdir(mode=0o700, parents=True)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.bind(str(self.endpoint))
        self.endpoint.chmod(0o600)
        before = self.endpoint.stat().st_ino
        _, unavailable, call_unavailable = self._mcp(
            _initialize(), _message('notifications/initialized'),
            _message('tools/list', 2), _message('tools/call', 3, name=_STATUS_TOOL),
        )
        for response in (unavailable, call_unavailable):
            equal(response['error']['code'], -32003)
        equal(self.endpoint.stat().st_ino, before)
        self.endpoint.unlink()

    def _hook(self, event, **metadata):
        data = json.dumps({'session_id': _SESSION, 'hook_event_name': event, **metadata}).encode()
        result = _run(self._argv('hook', event), data)
        return result.returncode, result.stdout, result.stderr

    def _status_call(self):
        _, status = self._mcp(_initialize(), _message('notifications/initialized'),
                              _message('tools/call', 'first', name=_STATUS_TOOL))
        [content] = status['result']['content']
        equal(json.loads(content['text']), {'status': 'ready', 'rpc_version': 1})
        return self.endpoint.stat().st_ino

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS automatic startup')
    def test_hook_starts_after_validation_and_reuses_one_owner(self):
        equal(self._hook('Stop', stop_hook_active=True), (0, b'', b''))
        equal(self._hook('PreToolUse', tool_name='Read')[0], 1)
        equal(list(self.profile.iterdir()), [])
        equal(self._hook('Stop'), (0, b'', b''))
        original = self.endpoint.stat().st_ino
        self._expect_state('status', 'running')
        equal(self._hook('UserPromptSubmit', prompt='private'), (0, b'', b''))
        for event in ('PreToolUse', 'PostToolUse'):
            equal(self._hook(event, tool_use_id='tool-id', tool_name='Read'), (0, b'', b''))
        equal(self._status_call(), original)
        equal(self.endpoint.stat().st_ino, original)

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS automatic startup')
    def test_mcp_cold_call_and_concurrent_hook_discovery(self):
        original = self._status_call()
        self._expect_state('status', 'running')
        equal(self._status_call(), original)
        self._expect_state('stop', 'stopped')
        with ThreadPoolExecutor(max_workers=4) as pool:
            listing = pool.submit(self._mcp, _initialize(), _message('notifications/initialized'),
                                  _message('tools/list', 2))
            stop = pool.submit(self._hook, 'Stop')
            calls = [pool.submit(self._status_call) for _ in range(2)]
            _, catalog = listing.result()
            equal(catalog['result']['tools'][0]['name'], _STATUS_TOOL)
            equal(stop.result(), (0, b'', b''))
            for call in calls:
                equal(call.result(), self.endpoint.stat().st_ino)
        self._expect_state('status', 'running')
