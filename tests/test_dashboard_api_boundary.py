"""Defense-in-depth tests of the v1 HTTP boundary."""

from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase

from fastapi import Request
from pydantic import TypeAdapter, ValidationError

from evolis.contracts.dashboard import RestartRequest
from evolis.surfaces.dashboard_api.access import APIError, authorize
from evolis.surfaces.dashboard_api.validation import read_body, read_parameters

_ORIGIN = 'http://127.0.0.1:8765'
_PUBLIC = 'https://operator.example.test'
_DASHBOARD = SimpleNamespace(authority='127.0.0.1:8765', url=_ORIGIN, public_action_origin=_PUBLIC,
                             operator_proxy_token='fixture-proxy', run_action_token='fixture-csrf',
                             direct_action_token='fixture-local-csrf')
_RUNS = '/api/v1/profiles/{profile}/runs'


def request(*, host='127.0.0.1:8765', client='127.0.0.1', headers=(), query=b'', body=b''):
    async def receive():
        return {'type': 'http.request', 'body': body}

    return Request({'type': 'http', 'headers': [(b'host', host.encode()), *headers],
                    'query_string': query, 'path_params': {'profile': 'default'}, 'client': (client, 12345)}, receive)


class BoundaryTests(IsolatedAsyncioTestCase):
    def test_reads_require_literal_loopback_and_expected_origin(self):
        authorize(request(), _DASHBOARD, write=False)
        for candidate in (
            request(host='localhost:8765'), request(client='192.0.2.4'),
            request(headers=((b'origin', b'https://other.example.test'),)),
            request(headers=((b'cookie', b'fixture=1'),)),
            request(headers=((b'sec-fetch-site', b'cross-site'),)),
        ):
            with self.subTest(candidate=candidate.headers), self.assertRaises(APIError) as caught:
                authorize(candidate, _DASHBOARD, write=False)
            self.assertEqual(caught.exception.status, 403)

    def test_write_requires_all_three_independent_checks(self):
        headers = [(b'origin', _PUBLIC.encode()), (b'x-evolis-operator-proxy', b'fixture-proxy'),
                   (b'x-evolis-csrf', b'fixture-csrf')]
        authorize(request(headers=headers), _DASHBOARD, write=True)
        for index, header in enumerate(headers):
            with self.subTest(header=header[0]), self.assertRaises(APIError) as caught:
                authorize(request(headers=headers[:index] + headers[index + 1:]), _DASHBOARD, write=True)
            self.assertEqual(caught.exception.status, 403)

    def test_direct_write_requires_endpoint_opt_in_exact_origin_and_distinct_csrf(self):
        origin = (b'origin', _ORIGIN.encode())
        csrf = (b'x-evolis-csrf', b'fixture-local-csrf')
        valid = request(headers=(origin, csrf, (b'sec-fetch-site', b'same-origin')))
        authorize(valid, _DASHBOARD, write=True, allow_direct=True)
        with self.assertRaises(APIError):
            authorize(valid, _DASHBOARD, write=True)
        for headers in ((origin,), (csrf,), (origin, (b'x-evolis-csrf', b'fixture-csrf')),
                        (origin, csrf, (b'x-evolis-operator-proxy', b'fixture-proxy')),
                        (origin, csrf, (b'sec-fetch-site', b'cross-site'))):
            with self.subTest(headers=headers), self.assertRaises(APIError) as caught:
                authorize(request(headers=headers), _DASHBOARD, write=True, allow_direct=True)
            self.assertEqual(caught.exception.status, 403)

    def test_query_is_strict_and_bound_to_operation(self):
        self.assertEqual(read_parameters(request(query=b'limit=10'), _RUNS, 'get'),
                         {'profile': 'default', 'limit': 10, 'sort': 'active_first'})
        for query in (b'limit=1&limit=2', b'limit=201', b'limit=true', b'unknown=1'):
            with self.subTest(query=query), self.assertRaises(APIError) as caught:
                read_parameters(request(query=query), _RUNS, 'get')
            self.assertEqual(caught.exception.status, 400)

    async def test_restart_body_cannot_supply_a_command_or_change_component(self):
        adapter = TypeAdapter(RestartRequest)
        for body in (b'{"component":"other"}', b'{"component":"daemon","command":"fixture"}'):
            headers = ((b'content-type', b'application/json'), (b'content-length', str(len(body)).encode()))
            with self.subTest(body=body), self.assertRaises(ValidationError):
                await read_body(request(headers=headers, body=body), adapter)
        body = b'{"component":"daemon"}'
        headers = ((b'content-type', b'application/json'), (b'content-length', str(len(body)).encode()))
        self.assertEqual(await read_body(request(headers=headers, body=body), adapter), RestartRequest(component='daemon'))
