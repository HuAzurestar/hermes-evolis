"""Exercise host CLI delivery boundaries against an isolated v1 Unix peer."""

import asyncio
import json
import sys
import tempfile
import unittest
from contextlib import suppress
from pathlib import Path

import test_daemon_cli_mcp as cli

from evolis.adapters.claude_code.spool import ObservationSpool
from evolis.contracts.rpc import HookEventRequest, InterceptDecision, PassDecision, ToolHook, encode_frame
from evolis.surfaces.daemon.server import UnixRPCServer

if sys.platform in {'darwin', 'linux'}:
    import fcntl

_PRIVATE = 'must-not-be-forwarded'
_SUCCESS = (0, b'', b'')


@unittest.skipUnless(sys.platform in {'darwin', 'linux'}, 'Unix RPC')
class HostDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='eh-')
        self.addCleanup(directory.cleanup)
        self.profile = Path(directory.name).resolve()
        self.endpoint = self.profile / 'evolis' / 'daemon' / 'rpc.sock'
        self.endpoint.parent.mkdir(mode=0o700, parents=True)
        self.spool = self.profile / 'evolis' / 'claude-spool'
        self.seen = []

    def _own_endpoint(self):
        # Advertise a live, locked fixture so the lifecycle can probe it but
        # cannot start a replacement if a business operation loses its reply.
        owner = (self.endpoint.parent / 'owner.lock').open('xb')
        self.addCleanup(owner.close)
        self.endpoint.with_name('owner.lock').chmod(0o600)
        fcntl.flock(owner, fcntl.LOCK_EX)
        owner.write(b'R')
        owner.flush()

    async def _launch(self, *args, data):
        argv = [sys.executable, '-IB', '-c', 'from evolis.cli import main; raise SystemExit(main())',
                *args, '--profile-root', str(self.profile)]
        result = await cli._launch(argv, data, 15)
        return result.returncode, result.stdout, result.stderr

    async def _hook(self, event):
        body = {'hook_event_name': event, 'session_id': '12345678-1234-4234-8234-123456789abc',
                'tool_use_id': 'call-1', 'tool_name': 'Read', 'prompt': _PRIVATE, 'tool_input': {'path': _PRIVATE},
                'tool_response': _PRIVATE, 'run_id': 'a' * 32, 'transcript_path': _PRIVATE,
                'route': _PRIVATE, 'capability': _PRIVATE}
        return await self._launch('hook', event, data=json.dumps(body).encode())

    async def _lose_reply(self, reader, writer):
        try:
            handshake = json.loads(await reader.readline())
            writer.write(encode_frame({'jsonrpc': '2.0', 'id': handshake['id'], 'result': {'version': 1}}))
            await writer.drain()
            if frame := await reader.readline():  # A lifecycle probe ends after handshake.
                self.seen.append(json.loads(frame))
        finally:
            writer.close()
            await writer.wait_closed()

    def test_spooled_observation_is_claimed_once_even_if_reply_is_lost(self):
        spool = ObservationSpool(self.spool)
        metadata = ToolHook(session_id='s', turn_id='t', call_id='c', tool_name='Read',
                            hook='post_tool_call', observe_only=True)
        request = HookEventRequest(jsonrpc='2.0', id='event', method='hook.event', params=metadata)
        spool.save(request)

        def disconnect(event):
            self.seen.append(event)
            raise ConnectionResetError

        with suppress(ConnectionResetError):
            spool.replay_one(disconnect)
        spool.replay_one(disconnect)
        cli.equal(self.seen, [request])
        metadata.capability = _PRIVATE
        try:
            spool.save(HookEventRequest(jsonrpc='2.0', id='forged', method='hook.event', params=metadata))
        except ValueError:
            pass
        else:
            raise AssertionError('A native grant must not enter the public spool')
        cli.equal(_PRIVATE.encode() in (self.spool / 'observations.sqlite3').read_bytes(), False)

    async def test_no_resend_or_spool_after_lost_reply(self):
        self._own_endpoint()
        async with await asyncio.start_unix_server(self._lose_reply, self.endpoint):
            self.endpoint.chmod(0o600)
            cli.equal(await self._hook('PostToolUse'), _SUCCESS)
            cli.equal(self.spool.exists(), False)
            code, output, error = await self._hook('Stop')
            cli.equal((code, output, b'no usable daemon decision' in error), (1, b'', True))
            data = b''.join([cli._initialize(), cli._message('notifications/initialized'),
                             cli._message('tools/call', 2, name='evolis_checkout', arguments={})])
            code, output, error = await self._launch('mcp', data=data)
            cli.equal((code, error), (0, b''))
            _, result = map(json.loads, output.splitlines())
            cli.equal((result['id'], result['error']['code']), (2, -32003))
        cli.equal([frame['method'] for frame in self.seen], ['hook.event', 'hook.event', 'tool.proxy'])
        cli.equal(self.seen[-1]['params']['name'], 'evolis_checkout')
        cli.equal(_PRIVATE in json.dumps(self.seen), False)

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS automatic startup')
    async def test_unowned_live_socket_is_never_adopted_on_mac(self):
        async with await asyncio.start_unix_server(self._lose_reply, self.endpoint):
            self.endpoint.chmod(0o600)
            inode = self.endpoint.stat().st_ino
            code, output, error = await self._hook('Stop')
            cli.equal((code, output, b'no usable daemon decision' in error), (1, b'', True))
            data = (cli._initialize() + cli._message('notifications/initialized')
                    + cli._message('tools/list', 2))
            code, output, error = await self._launch('mcp', data=data)
            cli.equal((code, error), (0, b''))
            _, result = map(json.loads, output.splitlines())
            cli.equal(result['error']['code'], -32003)
            cli.equal(self.endpoint.stat().st_ino, inode)
        cli.equal(self.seen, [])

    async def test_four_hooks_forward_only_metadata_and_cannot_allow_tools(self):
        self._own_endpoint()

        async def dispatch(request):
            self.seen.append(request.params)
            if request.params.hook == 'pre_tool_call':
                return InterceptDecision(decision='intercept', reason='Not available')
            return PassDecision(decision='pass')

        async with UnixRPCServer(self.endpoint, dispatch=dispatch):
            cli.equal(await self._hook('UserPromptSubmit'), _SUCCESS)
            code, output, error = await self._hook('PreToolUse')
            cli.equal((code, error), (0, b''))
            cli.equal(json.loads(output), {'hookSpecificOutput': {
                'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                'permissionDecisionReason': 'Not available',
            }})
            cli.equal(await self._hook('PostToolUse'), _SUCCESS)
            cli.equal(await self._hook('Stop'), _SUCCESS)
        cli.equal([(event.hook, event.observe_only) for event in self.seen], [
            ('pre_llm_call', False), ('pre_tool_call', False), ('post_tool_call', True), ('post_llm_call', False),
        ])
        for event in self.seen:
            cli.equal(event.run_id, None)
            cli.equal(_PRIVATE in event.model_dump_json(), False)
