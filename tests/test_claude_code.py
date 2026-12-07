import asyncio
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from evolis.adapters.claude_code.adapter import ClaudeCodeAdapter
from evolis.contracts.rpc import HookEventRequest, InterceptDecision, PassDecision, PromptDecision
from evolis.ports.host import HostTier, host_tier
from evolis.surfaces.daemon.server import UnixRPCServer

SESSION = '12345678-1234-4234-8234-123456789abc'
CANARY = 'not-for-the-daemon-or-spool'


@unittest.skipUnless(sys.platform in ('darwin', 'linux'), 'Unix socket fixture')
class ClaudeHookTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='cc-')
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.socket = root / 's'
        self.spool = root / 'observations'
        self.received = []

    async def hook(self, event, **payload):
        process = await asyncio.create_subprocess_exec(
            sys.executable, '-I', '-c', 'from evolis.cli import main; raise SystemExit(main())',
            'hook', event, '--socket', str(self.socket), '--spool', str(self.spool),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(json.dumps({
                'hook_event_name': event, 'session_id': SESSION, **payload,
            }).encode()), timeout=10)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        return process.returncode, stdout, stderr

    async def dispatch(self, request):
        self.assertIsInstance(request, HookEventRequest)
        self.received.append(request.params)
        return PassDecision(decision='pass')

    async def test_observation_spools_offline_and_replays_without_tool_body(self):
        self.assertEqual(await self.hook('PostToolUse', tool_use_id='offline', tool_name='Read',
                                        tool_input={'path': CANARY}, tool_response=CANARY), (0, b'', b''))
        path = self.spool / 'observations.sqlite3'
        self.assertNotIn(CANARY.encode(), path.read_bytes())
        async with UnixRPCServer(self.socket, dispatch=self.dispatch):
            self.assertEqual(await self.hook('PostToolUse', tool_use_id='live', tool_name='Read'), (0, b'', b''))
        self.assertEqual([event.call_id for event in self.received], ['live', 'offline'])
        self.assertTrue(all(event.observe_only and event.session_id == SESSION for event in self.received))
        with closing(sqlite3.connect(path)) as database:
            self.assertEqual(database.execute('SELECT count(*) FROM observations').fetchone(), (0,))

    async def test_stop_obeys_intercept_but_does_not_loop_or_run_prompt(self):
        async def intercept(request):
            self.received.append(request.params)
            return InterceptDecision(decision='intercept', reason='Proceed with the next Task.')

        async with UnixRPCServer(self.socket, dispatch=intercept):
            code, output, error = await self.hook('Stop', stop_hook_active=False)
            self.assertEqual((code, error), (0, b''))
            self.assertEqual(json.loads(output), {'decision': 'block', 'reason': 'Proceed with the next Task.'})
            self.assertEqual(await self.hook('Stop', stop_hook_active=True), (0, b'', b''))
        self.assertEqual(len(self.received), 1)
        self.assertFalse(self.received[0].observe_only)
        code, output, error = await self.hook('Stop')
        self.assertEqual((code, output), (1, b''))
        self.assertIn(b'no usable daemon decision', error)
        self.assertFalse(self.spool.exists())

        async def prompt(_request):
            return PromptDecision(decision='prompt', prompt=CANARY)

        async with UnixRPCServer(self.socket, dispatch=prompt):
            code, output, error = await self.hook('Stop')
        self.assertEqual((code, output), (1, b''))
        self.assertNotIn(CANARY.encode(), error)

    async def test_denied_or_malformed_observation_does_not_spool(self):
        async with UnixRPCServer(self.socket):
            self.assertEqual(await self.hook('PostToolUse', tool_use_id='denied', tool_name='Read'), (0, b'', b''))
        self.assertEqual(await self.hook('PostToolUse', tool_name='Read'), (0, b'', b''))
        self.assertFalse(self.spool.exists())


class ClaudeAdapterTests(unittest.TestCase):
    def test_host_capability_and_explicit_resume(self):
        with tempfile.TemporaryDirectory() as path:
            workspace = Path(path)
            executable = workspace / 'claude'
            commands = []
            adapter = ClaudeCodeAdapter(executable, workspace, resume_runner=commands.append)
            self.assertEqual(host_tier(adapter.capabilities), HostTier.HOOKS_AND_RESUME)
            with self.assertRaisesRegex(RuntimeError, 'not configured'):
                adapter.call_mcp('evolis_run', {})
            with self.assertRaisesRegex(ValueError, 'session UUID'):
                adapter.resume('--continue', 'next')
            self.assertEqual(commands, [])
            adapter.resume(SESSION, '--not-an-option')
            self.assertEqual(len(commands), 1)
            self.assertEqual(commands[0].argv, (str(executable), '--resume', SESSION, '--print'))
            self.assertEqual(commands[0].stdin, '--not-an-option')
            self.assertEqual(commands[0].cwd, workspace)
            with self.assertRaisesRegex(RuntimeError, 'runner is not configured'):
                ClaudeCodeAdapter(executable, workspace).resume(SESSION, 'next')
