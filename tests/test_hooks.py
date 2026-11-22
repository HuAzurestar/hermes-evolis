from contextlib import closing
from http.client import HTTPConnection
import json
import threading
import unittest
from unittest.mock import patch

from evolis import _plugin as plugin
from evolis.dashboard import DashboardServer


class Context:
    def __init__(self, port=None):
        self.hooks = {}
        self.port = port

    def get_config(self, key):
        assert key == "dashboard_port"
        return self.port

    def register_hook(self, name, hook):
        self.hooks[name] = hook


class HookTests(unittest.TestCase):
    def setUp(self):
        # These tests observe the relay without loading the Hermes tool registry.
        probe = patch.object(plugin, '_register_run_tools', return_value=lambda event: None)
        self.addCleanup(probe.stop)
        probe.start()

    def test_local_http_preserves_native_identity_and_not_business_success(self):
        with DashboardServer(0) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                ctx = Context(server.server_port)
                plugin.register(ctx)
                self.assertEqual(tuple(ctx.hooks), ('pre_llm_call', 'post_llm_call',
                                                     'pre_tool_call', 'post_tool_call'))
                ids = dict(session_id='session', turn_id='turn')
                tool = dict(ids, tool_call_id='call', tool_name='read_file', args={'secret': 'private'})
                sequence = [('pre_llm_call', dict(ids, user_message='private')),
                            ('pre_tool_call', tool),
                            ('post_tool_call', dict(tool, status='error', duration_ms=0, result='private')),
                            ('post_llm_call', dict(ids, assistant_response='private'))]
                relay = ctx.hooks['pre_llm_call'].args[2]
                # Observe the worker after the fourth real HTTP request returns.
                sent = threading.Event()
                original = relay._send

                def send(event):
                    original(event)
                    if event['hook'] == 'post_llm_call':
                        sent.set()

                relay._send = send
                for name, facts in sequence:
                    self.assertIsNone(ctx.hooks[name](**facts))
                self.assertTrue(sent.wait(5))
                self.assertEqual(len(server.events), 4)
                self.assertNotIn('private', ''.join(e.body for e in server.events))
                events = [json.loads(e.body) for e in server.events]
                self.assertEqual([e['hook'] for e in events], [name for name, _ in sequence])
                self.assertTrue(all(e['session_id'] == 'session' and e['turn_id'] == 'turn' for e in events))
                self.assertEqual([e['tool_call_id'] for e in events], ['unknown', 'call', 'call', 'unknown'])
                self.assertEqual(events[2]['status'], 'error')
                self.assertEqual(events[2]['duration_ms'], 0)
                self.assertNotIn('status', events[1])
                with closing(HTTPConnection('127.0.0.1', server.server_port, timeout=5)) as connection:
                    connection.request('GET', '/')
                    page = connection.getresponse().read().decode()
                    self.assertIn('&quot;status&quot;: &quot;error&quot;', page)
            finally:
                server.shutdown()
                thread.join(5)

    def test_does_not_invent_ids_or_status(self):
        with patch.object(plugin.Thread, 'start'):
            relay = plugin._Relay(8765)
        self.assertIsNone(relay.observe('post_tool_call', task_id='not-a-session', turn_id='',
                                        tool_call_id=object(), result='{"success": true}'))
        self.assertEqual(relay.events.get_nowait(), {'hook': 'post_tool_call', 'session_id': 'unknown',
                         'turn_id': 'unknown', 'tool_call_id': 'unknown', 'tool_name': 'unknown',
                         'status': 'unknown'})

    def test_stalled_transport_and_full_queue_do_not_block_callbacks(self):
        active, release, drained = threading.Event(), threading.Event(), threading.Event()

        def send(_relay, event):
            if event['turn_id'] == 'first':
                active.set()
                release.wait(5)
                raise ConnectionError('dashboard unavailable')
            if event['turn_id'] == 'last-queued':
                drained.set()

        with patch.object(plugin._Relay, '_send', send):
            relay = plugin._Relay(8765)
            self.addCleanup(release.set)
            relay.observe('pre_tool_call', turn_id='first')
            self.assertTrue(active.wait(2))
            for _ in range(99):
                self.assertIsNone(relay.observe('pre_tool_call'))
            self.assertIsNone(relay.observe('post_tool_call', turn_id='last-queued'))
            self.assertIsNone(relay.observe('post_llm_call', turn_id='dropped'))
            self.assertEqual(relay.events.qsize(), 100)
            self.assertFalse(drained.is_set())
            release.set()
            self.assertTrue(drained.wait(2))
            self.assertTrue(relay.events.empty())

    def test_disabled_or_non_port_configuration_stays_passive(self):
        for value in (None, 0, 65536, 'https://example.com', '8765', True):
            with self.subTest(value=value):
                with patch.object(plugin, '_Relay') as relay:
                    ctx = Context(value)
                    plugin.register(ctx)
                    self.assertEqual(len(ctx.hooks), 4)
                    self.assertTrue(all(callback() is None for callback in ctx.hooks.values()))
                    relay.assert_not_called()
