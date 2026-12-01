"""Run with the installed Hermes source on PYTHONPATH to exercise its actual registries."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from evolis._plugin.live_wait import LiveWaitBridge, Surface, tag

try:
    from gateway import session_server_requests as owner
    from tui_gateway import server_requests as tui
    from tools import clarify_gateway as im
except ImportError:
    owner = None


@unittest.skipUnless(owner, 'requires installed Hermes source')
class TransportTests(unittest.TestCase):
    marker = '[Evolis fixture]'
    receipt = {'responses': [{'user_response': ['a', 'b']}]}

    def test_owner_stream_batch_is_withdrawn(self):
        opened = Event()
        cancelled = []
        stream = SimpleNamespace(fanout=SimpleNamespace(transports=lambda: [1], write=lambda _: opened.set()),
                                 publish=lambda sid, event, **_: cancelled.append(event))
        surface = Surface(None, '', sid='s', events=stream)
        bridge = LiveWaitBridge(surface, lambda: dict(source='evolis_dashboard', interaction_result=self.receipt), self.marker)
        with ThreadPoolExecutor() as pool:
            future = pool.submit(owner.ask_viewer_result, stream, 's', 'clarify',
                                 {'questions': [dict(question=tag(self.marker, 0)+'Which?', qid='q0')]},
                                 timeout=2, qids=['q0'])
            self.assertTrue(opened.wait(1))
            bridge.start()
            try:
                self.assertEqual(future.result(3), {'answers': {'q0': '["a", "b"]'}, 'outcome': 'submitted'})
                self.assertEqual(cancelled[0]['reason'], 'resolved')
            finally:
                bridge.close()

    def test_tui_secret_cancel_is_pinned_and_answerless(self):
        opened = Event()
        peer = SimpleNamespace(write=lambda _: opened.set())
        surface = Surface(None, '', sid='s', tui=tui, peer=peer)
        with patch.object(tui, '_emit') as emit, ThreadPoolExecutor() as pool:
            future = pool.submit(tui.send, 'secret', 's', {'env_var': 'GH_TOKEN', 'prompt': self.marker},
                                 timeout=2, transport=peer)
            self.assertTrue(opened.wait(1))
            surface.settle(self.marker, {'provided_keys': ['GH_TOKEN'], 'injected': True})
            self.assertEqual(future.result(3), {'value': ''})
            self.assertEqual(emit.call_args.args[0], 'request.cancel')

    def test_im_never_resolves_another_prompt_on_same_route(self):
        surface = Surface(None, 'route')
        entry = im.register('native-im-id', 'route', tag(self.marker, 0)+'Which?', ['a', 'b'], True)
        try:
            surface.settle('foreign', self.receipt)
            self.assertFalse(entry.event.is_set())
            surface.settle(self.marker, self.receipt)
            self.assertEqual(entry.response, '["a", "b"]')
        finally:
            im.clear_session('route')
