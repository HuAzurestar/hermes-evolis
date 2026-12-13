"""The optional Hermes registry and the Evolis gateway have distinct owners."""

import sys
import unittest
from unittest.mock import ANY, Mock, patch

import evolis.gateway
from evolis._plugin.live_wait import Surface, tag


class HostRegistryTests(unittest.TestCase):
    def test_only_the_host_registry_resolves_the_matching_stream(self):
        stream = object()
        surface = Surface(None, '', events=stream, sid='session')
        row = {'qid': 'q', 'question': tag('marker', 0) + 'Choice?'}
        frame = {'method': 'clarify', 'params': {'questions': [row]}, 'id': 'request'}
        host = Mock()
        host.open_requests.return_value = [frame]
        modules = {'gateway.session_server_requests': host, 'evolis.gateway.session_server_requests': None}
        with patch.dict(sys.modules, modules):
            surface.settle('marker', {'responses': [{'user_response': 'yes'}]})
        host.open_requests.assert_called_once_with(stream, 'session')
        result = {'answers': {'q': 'yes'}, 'outcome': 'submitted'}
        host.resolve.assert_called_once_with({'jsonrpc': '2.0', 'id': 'request', 'result': result}, session_ok=ANY)
        accepts = host.resolve.call_args.kwargs['session_ok']
        if not accepts('session', stream) or accepts('other', stream) or accepts('session', object()):
            self.fail('Host resolution must be pinned to both session and stream')

    def test_missing_host_never_routes_to_evolis_gateway(self):
        with patch.dict(sys.modules, {'gateway': evolis.gateway, 'gateway.session_server_requests': None}):
            Surface(None, '').settle('unused', {})
            try:
                Surface(None, '', events=object(), sid='session').settle('marker', {})
            except ModuleNotFoundError as exc:
                if exc.name != 'gateway.session_server_requests':
                    raise
            else:
                self.fail('A missing Hermes registry must not be replaced by the Evolis gateway')
