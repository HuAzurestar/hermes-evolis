import asyncio
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from evolis.contracts.rpc import MAX_FRAME_BYTES, ToolListResult, encode_frame
from evolis.surfaces.daemon.dispatch import ProductionDispatch
from evolis.surfaces.daemon.runtime import daemon_runtime
from evolis.surfaces.daemon.server import UnixRPCServer


@unittest.skipUnless(sys.platform in {'linux', 'darwin'}, 'requires supported Unix peer credentials')
class UnixRPCServerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='erpc-')
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'rpc'

    async def connect(self):
        reader, writer = await asyncio.open_unix_connection(self.path)
        self.addAsyncCleanup(writer.wait_closed)
        self.addCleanup(writer.close)
        return reader, writer

    async def receive(self, reader):
        return json.loads(await asyncio.wait_for(reader.readline(), 5))

    async def exchange(self, reader, writer, message_id, method, params):
        writer.write(encode_frame({'jsonrpc': '2.0', 'id': message_id, 'method': method, 'params': params}))
        await writer.drain()
        return await self.receive(reader)

    async def test_negotiation_persistent_connection_and_default_deny(self):
        context = {'session_id': 's', 'turn_id': 't'}
        async with UnixRPCServer(self.path):
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
            reader, writer = await self.connect()
            early = await self.exchange(reader, writer, 1, 'tool.list', context)
            self.assertEqual((early['id'], early['error']['code']), (1, -32001))
            incompatible = await self.exchange(reader, writer, 2, 'handshake', {'versions': [2]})
            self.assertEqual(incompatible['error']['code'], -32002)
            compatible = await self.exchange(reader, writer, '3', 'handshake', {'versions': [2, 1]})
            self.assertEqual(compatible, {'jsonrpc': '2.0', 'id': '3', 'result': {'version': 1}})
            denied = await self.exchange(reader, writer, 4, 'tool.list', context)
            self.assertEqual(denied['error']['code'], -32004)
            other_reader, other_writer = await self.connect()
            fresh = await self.exchange(other_reader, other_writer, 5, 'tool.list', context)
            self.assertEqual(fresh['error']['code'], -32001)
        self.assertFalse(self.path.exists())
        self.assertEqual(await asyncio.wait_for(reader.read(), 5), b'')

    async def test_authorized_application_dispatch_and_protocol_errors(self):
        seen = []

        async def dispatch(request):
            seen.append(request.method)
            return ToolListResult(tools=[])

        async with UnixRPCServer(self.path, dispatch=dispatch):
            reader, writer = await self.connect()
            await self.exchange(reader, writer, 1, 'handshake', {'versions': [1]})
            unknown = await self.exchange(reader, writer, 2, 'unknown', {})
            invalid = await self.exchange(reader, writer, '2', 'tool.list', {})
            valid = await self.exchange(reader, writer, 3, 'tool.list', {'session_id': 's', 'turn_id': 't'})
            self.assertEqual((unknown['id'], unknown['error']['code']), (2, -32601))
            self.assertEqual((invalid['id'], invalid['error']['code']), ('2', -32602))
            self.assertEqual(valid['result'], {'tools': []})
            self.assertEqual(seen, ['tool.list'])

    async def test_reject_wrong_peer_before_dispatch(self):
        with patch('evolis.surfaces.daemon.server.peer_uid', return_value=os.getuid() + 1):
            async with UnixRPCServer(self.path):
                reader, _ = await self.connect()
                self.assertEqual(await asyncio.wait_for(reader.read(), 5), b'')

    async def test_production_catalog_does_not_grant_workflow_authority(self):
        context = {'session_id': 'claimed-session', 'turn_id': 'claimed-turn', 'run_id': 'a' * 32}
        async with UnixRPCServer(self.path, dispatch=ProductionDispatch()):
            reader, writer = await self.connect()
            await self.exchange(reader, writer, 1, 'handshake', {'versions': [1]})
            catalog = await self.exchange(reader, writer, 2, 'tool.list', context)
            names = [tool['name'] for tool in catalog['result']['tools']]
            self.assertEqual(names, ['evolis_daemon_status'])
            args = {'context': {**context, 'call_id': 'original-call'}, 'name': names[0], 'arguments': {}}
            status = await self.exchange(reader, writer, 3, 'tool.proxy', args)
            self.assertEqual(status['result']['output'], {'status': 'ready', 'rpc_version': 1})
            extra = await self.exchange(reader, writer, 4, 'tool.proxy', {**args, 'arguments': {'extra': True}})
            self.assertEqual(extra['error']['code'], -32602)
            denied = await self.exchange(reader, writer, 5, 'tool.proxy', {**args, 'name': 'evolis_checkout'})
            self.assertEqual(denied['error']['code'], -32004)

    async def test_runtime_closes_listener_and_reaps_direct_child(self):
        async with daemon_runtime(self.path, grace_seconds=0.01) as children:
            child = await children.spawn([sys.executable, '-c', 'import time; time.sleep(60)'])
            reader, writer = await self.connect()
            ready = await self.exchange(reader, writer, 1, 'handshake', {'versions': [1]})
            self.assertEqual(ready['result'], {'version': 1})
        self.assertFalse(self.path.exists())
        self.assertEqual(await asyncio.wait_for(reader.read(), 5), b'')
        self.assertLess(await asyncio.wait_for(child.wait(), 5), 0)
        with self.assertRaises(ChildProcessError):
            os.waitpid(child.pid, os.WNOHANG)

    async def test_existing_socket_is_not_replaced(self):
        async with UnixRPCServer(self.path):
            with self.assertRaises(OSError):
                async with UnixRPCServer(self.path):
                    self.fail('second listener displaced the original')
            reader, writer = await self.connect()
            result = await self.exchange(reader, writer, 1, 'handshake', {'versions': [1]})
            self.assertEqual(result['result'], {'version': 1})

    async def test_public_directory_is_rejected(self):
        self.path.parent.chmod(0o755)
        with self.assertRaises(PermissionError):
            async with UnixRPCServer(self.path):
                self.fail('listener accepted a public directory')
        self.assertFalse(self.path.exists())

    async def test_client_cap_does_not_interrupt_current_connection(self):
        async with UnixRPCServer(self.path, max_clients=1):
            reader, writer = await self.connect()
            await self.exchange(reader, writer, 1, 'handshake', {'versions': [1]})
            other, _ = await self.connect()
            self.assertEqual(await asyncio.wait_for(other.read(), 5), b'')
            current = await self.exchange(reader, writer, 2, 'tool.list', {'session_id': 's', 'turn_id': 't'})
            self.assertEqual(current['error']['code'], -32004)

    async def test_oversized_unterminated_frame_is_rejected(self):
        async with UnixRPCServer(self.path):
            reader, writer = await self.connect()
            writer.write(b'x' * MAX_FRAME_BYTES)
            await writer.drain()
            response = await self.receive(reader)
            self.assertEqual((response['id'], response['error']['code']), (None, -32700))
            self.assertEqual(await asyncio.wait_for(reader.read(), 5), b'')
