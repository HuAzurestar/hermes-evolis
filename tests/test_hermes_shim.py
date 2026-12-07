# ruff: noqa: PT009, PT027
import asyncio
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TypedDict

from evolis.contracts.rpc import (
    HookEventRequest,
    InterceptDecision,
    PassDecision,
    RPCRequest,
    ToolListRequest,
    ToolListResult,
    ToolProxyRequest,
    ToolProxyResult,
    ToolSpec,
    WireModel,
)
from evolis.surfaces.daemon.server import UnixRPCServer

if sys.platform in {'linux', 'darwin'}:
    from evolis.adapters.hermes.shim import HermesShim, ShimError


class Context(TypedDict):
    session_id: str
    turn_id: str


@unittest.skipUnless(sys.platform in {'linux', 'darwin'}, 'requires supported Unix peer credentials')
class HermesShimTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = TemporaryDirectory(prefix='esh-')
        self.addCleanup(root.cleanup)
        self.endpoint = Path(root.name) / 'rpc.sock'
        self.shim = HermesShim(self.endpoint, Path(root.name))
        self.context: Context = {'session_id': 'session-a', 'turn_id': 'turn-b'}
        self.requests: list[RPCRequest] = []

    async def dispatch(self, request: RPCRequest) -> WireModel:
        self.requests.append(request)
        if isinstance(request, ToolListRequest):
            return ToolListResult(tools=[ToolSpec(name='evolis_test', description='Example', input_schema={})])
        if isinstance(request, ToolProxyRequest):
            return ToolProxyResult(output=request.params.arguments)
        if not isinstance(request, HookEventRequest):
            raise AssertionError('Expected a hook request')
        if request.params.observe_only:
            return PassDecision(decision='pass')
        return InterceptDecision(decision='intercept', reason='Test decision')

    async def test_catalog_proxy_and_hook_against_v1_server(self):
        async with UnixRPCServer(self.endpoint, dispatch=self.dispatch):
            online = await asyncio.to_thread(self.shim.tools, **self.context)
            output = await asyncio.to_thread(self.shim.proxy, 'evolis_test', {'answer': 42},
                                             tool_call_id='original-id', **self.context)
            decision = await asyncio.to_thread(self.shim.hook, 'pre_llm_call', **self.context)
        offline = self.shim.tools(**self.context)
        self.assertEqual(offline, online)
        self.assertEqual(offline[0]['name'], 'evolis_test')
        self.assertEqual(output, {'answer': 42})
        self.assertEqual(decision, {'decision': 'intercept', 'reason': 'Test decision'})
        call = self.requests[1]
        if not isinstance(call, ToolProxyRequest):
            self.fail('Expected a tool proxy request')
        self.assertEqual(call.params.context.model_dump(exclude_none=True), dict(self.context, call_id='original-id'))

    async def test_offline_only_observations_pass_and_replay(self):
        with self.assertRaisesRegex(ShimError, 'no valid tool catalog'):
            self.shim.tools(**self.context)
        with self.assertRaisesRegex(ShimError, 'unavailable'):
            self.shim.proxy('evolis_test', {}, tool_call_id='not-sent', **self.context)
        with self.assertRaisesRegex(ShimError, 'unavailable'):
            self.shim.hook('pre_llm_call', **self.context)
        self.assertEqual(self.shim.hook('post_tool_call', tool=('observed', 'evolis_test'),
                                        observe_only=True, **self.context), {'decision': 'pass'})
        async with UnixRPCServer(self.endpoint, dispatch=self.dispatch):
            self.assertEqual(await asyncio.to_thread(self.shim.flush_observations), 1)
            self.assertEqual(await asyncio.to_thread(self.shim.flush_observations), 0)
        self.assertEqual(len(self.requests), 1)
        observed = self.requests[0]
        if not isinstance(observed, HookEventRequest):
            self.fail('Expected a replayed hook request')
        self.assertEqual(observed.params.model_dump(exclude_none=True), dict(self.context, observe_only=True,
                         hook='post_tool_call', call_id='observed', tool_name='evolis_test'))

    async def test_live_rejection_is_not_offline_fallback(self):
        async with UnixRPCServer(self.endpoint, dispatch=self.dispatch):
            await asyncio.to_thread(self.shim.tools, **self.context)
        async with UnixRPCServer(self.endpoint):
            with self.assertRaisesRegex(ShimError, 'rejected'):
                await asyncio.to_thread(self.shim.tools, **self.context)

    async def test_ambiguous_proxy_disconnect_is_not_retried(self):
        requests: list[bytes] = []

        async def disconnect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await reader.readline()
            writer.write(b'{"jsonrpc":"2.0","id":1,"result":{"version":1}}\n')
            await writer.drain()
            requests.append(await reader.readline())
            writer.close()
            await writer.wait_closed()

        async with await asyncio.start_unix_server(disconnect, path=self.endpoint):
            with self.assertRaises(ShimError):
                await asyncio.to_thread(self.shim.proxy, 'evolis_test', {}, tool_call_id='original-id',
                                        **self.context)
        self.assertEqual(len(requests), 1)
        self.assertIn(b'original-id', requests[0])
