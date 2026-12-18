"""Gateway Dashboard wire and route contracts, independent of history storage."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from fastapi import Request
from fastapi.routing import APIRoute
from pydantic import ValidationError

from evolis.contracts.dashboard import openapi_document
from evolis.contracts.dashboard_gateway import GatewayDetail, GatewayPage
from evolis.gateway import history
from evolis.surfaces.dashboard.dashboard_runs import ProfileViews
from evolis.surfaces.dashboard_api.routes import router

_LIST = '/api/v1/profiles/{profile}/gateway/operations'
_DETAIL = _LIST + '/{operation_id}'
_ID = 'ab' * 32
_OPERATION = {
    'operation_id': _ID, 'endpoint': 'github', 'source': 'gateway', 'purpose': 'read', 'caller': 'dashboard',
    'executor': 'gateway', 'status': 'completed', 'updated_at': '2026-01-01T00:00:00Z', 'run_id': None,
    'task': None, 'issue': None, 'reason': None, 'transport': None, 'step_count': 1,
}
_STEP = {
    'timestamp': None, 'action': 'read', 'caller': 'dashboard', 'executor': 'gateway', 'receipt': None,
    'reason': None, 'source': 'gateway',
}
_PAGE = {'profile': 'work', 'items': [_OPERATION], 'partial': False, 'truncated': False, 'window_hours': 24}
_RESULT = {'profile': 'work', 'operation': _OPERATION, 'steps': [_STEP]}


def _routes():
    return [route for route in router.routes if isinstance(route, APIRoute) and route.path.startswith(_LIST)]


class GatewayContractTests(TestCase):
    def test_registered_reads_match_openapi(self):
        paths = openapi_document()['paths']
        self.assertCountEqual([(r.path, r.methods, r.operation_id) for r in _routes()], [
            (_LIST, {'GET'}, 'listGatewayOperations'), (_DETAIL, {'GET'}, 'getGatewayOperation'),
        ])
        for route in _routes():
            self.assertEqual(set(paths[route.path]), {'get'})
            operation = paths[route.path]['get']
            self.assertEqual(operation['operationId'], route.operation_id)
            model = 'GatewayPage' if route.path == _LIST else 'GatewayDetail'
            response = operation['responses']['200']['content']['application/json']
            self.assertEqual(response['schema'], {'$ref': '#/components/schemas/' + model})
            params = {p['name']: p for p in operation['parameters']}
            self.assertEqual({k for k, p in params.items() if p['in'] == 'query'}, {'window_hours', 'endpoint'})
            self.assertFalse(params['window_hours']['required'])
            self.assertFalse(params['endpoint']['required'])
            self.assertEqual(params['window_hours']['schema'],
                             {'type': 'integer', 'minimum': 1, 'maximum': 720, 'default': 24})
            self.assertEqual(params['endpoint']['schema'],
                             {'type': 'string', 'enum': ['github', 'hermes', 'multica', 'gateway']})
            if route.path == _DETAIL:
                self.assertEqual(params['operation_id']['schema'], {'type': 'string', 'pattern': '^[0-9a-f]{64}$'})

    def test_closed_required_fields_and_json_round_trip(self):
        schemas = openapi_document()['components']['schemas']
        for name, example in (('GatewayPage', _PAGE), ('GatewayDetail', _RESULT),
                              ('GatewayOperation', _OPERATION), ('GatewayStep', _STEP)):
            schema = schemas[name]
            self.assertFalse(schema['additionalProperties'])
            self.assertEqual(set(schema['properties']), set(example))
            self.assertEqual(set(schema['required']), set(example))
        self.assertEqual(GatewayPage.model_validate_json(json.dumps(_PAGE)).model_dump(mode='json'), _PAGE)
        self.assertEqual(GatewayDetail.model_validate_json(json.dumps(_RESULT)).model_dump(mode='json'), _RESULT)
        for invalid in (dict(_RESULT, steps=[dict(_STEP, payload='not-for-display')]),
                        dict(_RESULT, operation=dict(_OPERATION, step_count=True)),
                        dict(_RESULT, operation=dict(_OPERATION, step_count='1'))):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError) as caught:
                GatewayDetail.model_validate_json(json.dumps(invalid))
            self.assertNotIn('not-for-display', str(caught.exception))


class GatewayRouteTests(IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        data = Path(temp.name).resolve()
        self.home = data / 'profiles' / 'work'
        self.home.mkdir(parents=True)
        (self.home / 'profile.yaml').touch()
        self.dashboard = SimpleNamespace(authority='127.0.0.1:8765', url='http://127.0.0.1:8765',
                                         operator_proxy_token='', run_views=ProfileViews(data, 'default'))

    async def _get(self, path, query=b'', *, profile='work', operation_id=_ID, client='127.0.0.1'):
        route = next(r for r in _routes() if r.path == path)
        params = {'profile': profile}
        if path == _DETAIL:
            params['operation_id'] = operation_id
        request = Request({'type': 'http', 'method': 'GET', 'client': (client, 12345),
                           'app': SimpleNamespace(state=SimpleNamespace(dashboard=self.dashboard)),
                           'headers': [(b'host', self.dashboard.authority.encode())], 'query_string': query,
                           'path_params': params})
        response = await route.endpoint(request)
        return response.status_code, json.loads(response.body)

    async def test_selected_profile_root_default_and_filtered_reads(self):
        with patch.object(history, 'list_operations', return_value=GatewayPage.model_validate(_PAGE)) as listing:
            self.assertEqual(await self._get(_LIST), (200, _PAGE))
            listing.assert_called_once_with(self.home, 'work', 24, None)
        with patch.object(history, 'get_operation', return_value=GatewayDetail.model_validate(_RESULT)) as detail:
            self.assertEqual(await self._get(_DETAIL, b'endpoint=github&window_hours=720'), (200, _RESULT))
            detail.assert_called_once_with(self.home, 'work', 720, 'github', _ID)
            detail.return_value = None
            status, error = await self._get(_DETAIL, b'window_hours=1')
            self.assertEqual((status, error['code']), (404, 'not_found'))
            detail.assert_called_with(self.home, 'work', 1, None, _ID)

    async def test_invalid_input_and_scope_rejected_before_history(self):
        with patch.object(history, 'list_operations') as listing, patch.object(history, 'get_operation') as detail:
            for path in (_LIST, _DETAIL):
                for query in (b'window_hours=0', b'window_hours=721', b'window_hours=1.5', b'window_hours=true',
                              b'window_hours=1&window_hours=2', b'endpoint=', b'endpoint=other',
                              b'endpoint=github&endpoint=hermes', b'profile=default'):
                    with self.subTest(path=path, query=query):
                        self.assertEqual((await self._get(path, query))[0], 400)
                self.assertEqual((await self._get(path, profile='missing'))[0], 404)
                self.assertEqual((await self._get(path, client='192.0.2.1'))[0], 403)
            for invalid in (_ID.upper(), _ID[:-1], _ID + '0', 'g' * 64):
                self.assertEqual((await self._get(_DETAIL, operation_id=invalid))[0], 400)
            listing.assert_not_called()
            detail.assert_not_called()
