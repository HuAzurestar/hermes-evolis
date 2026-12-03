"""Exercise actual registries with the installed Hermes interpreter and source."""
from concurrent.futures import ThreadPoolExecutor
from importlib import import_module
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
    tui = None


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
        assert tui is not None  # The class-level skip guards the Hermes imports.
        # Newer Hermes lazily imports its wire schemas on the first send.
        # Seeing Hermes source on PYTHONPATH does not install its dependencies.
        try:
            import_module('tui_gateway.contracts')
        except ImportError as exc:
            if exc.name in {'pydantic', 'pydantic_core', 'pydantic_core._pydantic_core'} and (
                    isinstance(exc, ModuleNotFoundError) or exc.name == 'pydantic_core._pydantic_core'):
                self.skipTest('Hermes TUI wire contracts require working Pydantic; use the Hermes interpreter')
            # Older Hermes versions did not have a contracts package. Do not
            # mask any other import failure in the real Hermes contracts.
            if not isinstance(exc, ModuleNotFoundError) or exc.name != 'tui_gateway.contracts':
                raise

        sent = []

        def write(frame):
            sent.append(frame)
            surface.settle(self.marker, {'provided_keys': ['GH_TOKEN'], 'injected': True})

        peer = SimpleNamespace(write=write)
        surface = Surface(None, '', sid='s', tui=tui, peer=peer)
        with patch.object(tui, '_emit') as emit:
            result = tui.send('secret', 's', {'env_var': 'GH_TOKEN', 'prompt': self.marker},
                              timeout=2, transport=peer)
            self.assertEqual(result, {'value': ''})
            self.assertEqual(len(sent), 1)
            emit.assert_called_once_with('request.cancel', 's', {
                'id': sent[0]['id'], 'method': 'secret', 'reason': 'resolved',
            })
            self.assertEqual(tui.open_requests('s'), [])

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
