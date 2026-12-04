"""Contract fixtures for the additive v0.4 daemon, config and secret surfaces."""

import copy
import json
from pathlib import Path
import tempfile
import unittest

from pydantic import ValidationError
from ruamel.yaml import YAML

from evolis.contracts import config, rpc, secrets
from evolis.project_context import load_projects, matched_projects
from evolis.workspace import WorkspaceError


CONTEXT = {'session_id': 'session-1', 'turn_id': 'turn-1', 'run_id': 'a' * 32}
CALL_CONTEXT = {**CONTEXT, 'call_id': 'call-1'}
VERSION = {'jsonrpc': '2.0', 'id': 1}
SENTINEL = 'private-material-sentinel'


def request(method, params):
    return {**VERSION, 'method': method, 'params': params}


def decode(method, params):
    return rpc.decode_request(rpc.encode_frame(request(method, params)))


class RpcContractTest(unittest.TestCase):
    def assert_protocol_error(self, code, call, *args):
        with self.assertRaises(rpc.ProtocolError) as caught:
            call(*args)
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(str(caught.exception), rpc.ERRORS[code])
        self.assertIsNone(caught.exception.__context__)

    def result(self, sent, payload):
        return rpc.decode_response(rpc.encode_frame({**VERSION, 'result': payload}), sent)

    def test_handshake_negotiates_only_an_offered_supported_integer_version(self):
        hello = decode('handshake', {'versions': [8, 1]})
        assert isinstance(hello, rpc.HandshakeRequest)
        self.assertEqual(rpc.negotiate_version(hello.params), rpc.HandshakeResult(version=1))
        self.assertEqual(self.result(hello, {'version': 1}), rpc.HandshakeResult(version=1))
        for invalid in (True, 1.0, '1', 0, 2):
            with self.subTest(invalid=invalid):
                self.assert_protocol_error(-32600, self.result, hello, {'version': invalid})
        future = decode('handshake', {'versions': [2]})
        assert isinstance(future, rpc.HandshakeRequest)
        self.assert_protocol_error(-32002, rpc.negotiate_version, future.params)
        self.assert_protocol_error(-32600, self.result, future, {'version': 1})
        self.assert_protocol_error(-32602, decode, 'handshake', {'versions': [True]})

    def test_hooks_and_all_decisions_round_trip(self):
        for payload in ({**CONTEXT, 'hook': 'pre_llm_call'},
                        {**CALL_CONTEXT, 'hook': 'pre_tool_call', 'tool_name': 'tool_one'}):
            sent = decode('hook.event', payload)
            self.assertEqual(rpc.encode_frame(sent), rpc.encode_frame(request('hook.event', payload)))
            for kind, field, value in (('pass', None, None), ('intercept', 'reason', 'Approval required'),
                                       ('resume', 'continuation_id', 'c1'), ('prompt', 'prompt', 'Hello\nworld')):
                with self.subTest(hook=payload['hook'], decision=kind):
                    result = {'decision': kind}
                    if field is not None and value is not None:
                        result[field] = value
                    self.assertEqual(self.result(sent, result).model_dump(), result)
        self.assert_protocol_error(-32602, decode, 'hook.event', {**CONTEXT, 'hook': 'post_tool_call'})
        self.assert_protocol_error(-32602, decode, 'hook.event', {**CONTEXT, 'hook': 'post_llm_call',
                                                                 'prompt': SENTINEL})

    def test_observations_cannot_steer_and_tool_methods_are_typed(self):
        observed = decode('hook.event', {**CONTEXT, 'hook': 'pre_llm_call', 'observe_only': True})
        self.assertIsInstance(self.result(observed, {'decision': 'pass'}), rpc.PassDecision)
        self.assert_protocol_error(-32600, self.result, observed, {'decision': 'resume', 'continuation_id': 'c1'})
        listing = decode('tool.list', CONTEXT)
        listed = self.result(listing, {'tools': [{'name': 'status', 'description': 'Current status',
                                                  'input_schema': {'type': 'object'}}]})
        assert isinstance(listed, rpc.ToolListResult)
        self.assertEqual(listed.tools[0].name, 'status')
        proxy = decode('tool.proxy', {'context': CALL_CONTEXT, 'name': 'status', 'arguments': {'query': '状态'}})
        assert isinstance(proxy, rpc.ToolProxyRequest)
        self.assertEqual(proxy.params.context.call_id, 'call-1')
        self.assertEqual(self.result(proxy, {'output': {'success': True}}), rpc.ToolProxyResult(output={'success': True}))
        self.assert_protocol_error(-32602, decode, 'tool.proxy',
                                   {'context': CONTEXT, 'name': 'status', 'arguments': {}})

    def test_strict_framing_and_envelopes(self):
        for raw in (b'', b'{}', b'{}\r\n', b'{}\n{}\n', b'{"id":1,"id":2}\n', b'{"x":{"id":1,"id":2}}\n',
                    b'{"x":1e1000}\n', b'{"x":NaN}\n', b'{"x":"\\ud800"}\n', b'\xff\n',
                    b'\xef\xbb\xbf{}\n', b' ' * rpc.MAX_FRAME_BYTES + b'\n'):
            with self.subTest(prefix=raw[:50]):
                self.assert_protocol_error(-32700, rpc.decode_request, raw)
        for body in ([], {key: value for key, value in request('tool.list', CONTEXT).items() if key != 'id'},
                     {**request('tool.list', CONTEXT), 'id': True},
                     {**request('tool.list', CONTEXT), 'id': 2**53}, {**request('tool.list', CONTEXT), 'id': None}):
            self.assert_protocol_error(-32600, rpc.decode_request, json.dumps(body).encode() + b'\n')
        self.assert_protocol_error(-32601, decode, SENTINEL, {})
        self.assert_protocol_error(-32602, decode, 'tool.list', {**CONTEXT, 'turn_id': 42})
        self.assert_protocol_error(-32600, rpc.encode_frame, {'too_large': 'a' * rpc.MAX_FRAME_BYTES})

    def test_error_codes_correlation_and_no_raw_diagnostics(self):
        sent = decode('tool.list', CONTEXT)
        for code, message in rpc.ERRORS.items():
            response = rpc.ErrorResponse.model_validate({**VERSION, 'error': {'code': code, 'message': message}})
            self.assertEqual(rpc.decode_response(rpc.encode_frame(response), sent), response)
        unavailable = {'code': -32003, 'message': 'Daemon unavailable'}
        for response in ({**VERSION, 'id': '1', 'error': unavailable},
                         {**VERSION, 'id': None, 'error': unavailable},
                         {**VERSION, 'error': {**unavailable, 'message': SENTINEL}},
                         {**VERSION, 'error': {**unavailable, 'code': -32003.0}},
                         {**VERSION, 'error': {**unavailable, 'data': SENTINEL}},
                         {**VERSION, 'error': unavailable, 'result': {'tools': []}}):
            self.assert_protocol_error(-32600, rpc.decode_response, rpc.encode_frame(response), sent)
        parse_error = {'jsonrpc': '2.0', 'id': None, 'error': {'code': -32700, 'message': 'Parse error'}}
        decoded = rpc.decode_response(rpc.encode_frame(parse_error), sent)
        assert isinstance(decoded, rpc.ErrorResponse)
        self.assertIsNone(decoded.id)


REGISTRY = '''\
projects:
  app:
    repositories: {primary: Example/App, docs: 'local:docs'}
    match:
      multica_project_id: '8d6da58d-776f-4b96-84ef-d43544988fb1'
      issue_prefix: DEMO
      title_prefix: 'Demo |'
      label: [demo-docs, app]
    defaults: {repositories: primary}
    repository_auth: {example/app: EVOLIS_GITHUB_TOKEN_APP}
  other:
    repositories: {primary: Example/Other}
default_project: app
'''


class ConfigContractTest(unittest.TestCase):
    def test_profile_settings_defaults_and_precedence(self):
        cfg = config.resolve_config()
        self.assertEqual((cfg.profile, cfg.hermes_python, cfg.hermes_tui_dir), ('evolis', None, None))
        self.assertEqual((cfg.dashboard.listen_host, cfg.dashboard.listen_port, cfg.dashboard.exposure_mode),
                         ('127.0.0.1', 8765, 'local'))
        self.assertFalse(cfg.allow_local_cli_wake)
        self.assertFalse(cfg.secret_allow_keyfile)
        data = {'profile': 'yaml-profile', 'hermes_python': '/yaml/python', 'hermes_tui_dir': '/yaml/ui',
                'allow_local_cli_wake': True, 'dashboard': {'listen_host': '::1', 'listen_port': 9000}}
        env = {'EVOLIS_PROFILE': 'env-profile', 'HERMES_PYTHON': '/env/python', 'HERMES_TUI_DIR': '/env/ui',
               'EVOLIS_DASHBOARD_LISTEN_PORT': '8000', 'EVOLIS_ALLOW_LOCAL_CLI_WAKE': '0',
               'EVOLIS_SECRET_ALLOW_KEYFILE': '1', 'EVOLIS_SECRET_MASTER_KEY': SENTINEL}
        cfg = config.resolve_config(yaml=data, env=env)
        self.assertEqual((cfg.profile, cfg.hermes_python, cfg.hermes_tui_dir),
                         ('env-profile', '/env/python', '/env/ui'))
        self.assertEqual(cfg.dashboard.listen_port, 8000)
        self.assertTrue(cfg.secret_allow_keyfile)
        self.assertFalse(cfg.allow_local_cli_wake)
        cfg = config.resolve_config(yaml=data, env=env, cli={'profile': 'cli-profile', 'hermes_python': None,
                                    'secret_allow_keyfile': False, 'dashboard': {'listen_port': 0}})
        self.assertEqual((cfg.profile, cfg.hermes_python, cfg.hermes_tui_dir), ('cli-profile', None, '/env/ui'))
        self.assertEqual((cfg.dashboard.listen_host, cfg.dashboard.listen_port), ('::1', 0))
        self.assertFalse(cfg.secret_allow_keyfile)
        self.assertNotIn(SENTINEL, cfg.model_dump_json())
        self.assertEqual(config.EvolisConfig.model_validate_json(cfg.model_dump_json()), cfg)
        self.assertEqual(data['dashboard']['listen_port'], 9000)

    def test_remote_preview_settings_resolve_across_layers(self):
        origin = 'https://qa-node.demo-tailnet.ts.net:8443'
        data = {'dashboard': {'exposure_mode': 'tailscale_serve', 'base_path': '/preview/qa'}}
        env = {'EVOLIS_DASHBOARD_PUBLIC_ORIGIN': origin,
               'EVOLIS_DASHBOARD_ALLOW_TAILSCALE_USERS': 'first@example.com,second@example.com'}
        result = config.resolve_config(yaml=data, env=env,
                                       cli={'dashboard': {'allow_tailscale_users': ['cli@example.com']}})
        self.assertEqual(result.dashboard.public_origin, origin)
        self.assertEqual(result.dashboard.base_path, '/preview/qa')
        self.assertEqual(result.dashboard.allow_tailscale_users, ['cli@example.com'])
        result = config.resolve_config(yaml=data, env={**env, 'EVOLIS_DASHBOARD_EXPOSURE_MODE': 'tailscale_direct',
                                                      'EVOLIS_DASHBOARD_LISTEN_HOST': '100.64.0.1'})
        self.assertEqual(result.dashboard.exposure_mode, 'tailscale_direct')
        self.assertEqual(result.dashboard.listen_host, '100.64.0.1')
        self.assertEqual(result.dashboard.allow_tailscale_users, ['first@example.com', 'second@example.com'])

    def test_invalid_profile_and_preview_settings_are_rejected(self):
        for args in (
            {'yaml': {'profile': '../default'}}, {'yaml': {'hermes_python': '\x00'}},
            {'cli': {'hermes_tui_dir': ' '}}, {'yaml': {'allow_local_cli_wake': 1}},
            {'env': {'EVOLIS_ALLOW_LOCAL_CLI_WAKE': 'true'}, 'cli': {'allow_local_cli_wake': False}},
            {'cli': {'secret_allow_keyfile': '0'}}, {'yaml': {'secret_master_key': SENTINEL}},
            {'env': {'EVOLIS_DASHBOARD_LISTEN_PORT': '65536'}}, {'cli': {'dashboard': {'listen_port': True}}},
            {'yaml': {'dashboard': {'listen_host': '0.0.0.0'}}}, {'yaml': {'dashboard': {'exposure_mode': 'public'}}},
            {'yaml': {'dashboard': {'exposure_mode': 'tailscale_serve'}}},
            {'yaml': {'dashboard': {'allow_tailscale_users': ['qa@example.com']}}},
            {'env': {'EVOLIS_DASHBOARD_PUBLIC_ORIGIN': 'https://node.demo.ts.net:443'},
             'cli': {'dashboard': {'public_origin': None}}},
            {'env': {'EVOLIS_DASHBOARD_BASE_PATH': '/../qa'}},
            {'env': {'EVOLIS_DASHBOARD_ALLOW_TAILSCALE_USERS': 'qa@example.com,qa@example.com'}},
        ):
            with self.subTest(args=args), self.assertRaises(ValueError) as caught:
                config.resolve_config(**args)
            self.assertNotIn(SENTINEL, str(caught.exception))

    def test_registry_default_wire_dumps_round_trip_omitted_nested_fields(self):
        data = {'global': {'trackers': 'tracker'}, 'projects': {
            'app': {'repositories': {'app': 'Example/App'}, 'match': {'label': 'app'},
                    'workflow_configs': {'build': {'repositories': 'app'}},
                    'hosts': {'laptop': {'platform': 'macos'}, 'preview': {'platform': 'linux', 'preview': {
                        'exposure_mode': 'local', 'public_origin': None}}}}}}
        model = config.ProjectsConfig.model_validate(data)
        self.assertIsNone(model.default_project)
        wire = model.model_dump(by_alias=True)
        self.assertNotIn('default_project', wire)
        self.assertEqual(wire['global'], {'trackers': 'tracker'})
        project = wire['projects']['app']
        self.assertNotIn('multica_inventory', project)
        self.assertNotIn('preview', project['hosts']['laptop'])
        self.assertNotIn('path_prefix', project['hosts']['preview']['preview'])
        self.assertIsNone(project['hosts']['preview']['preview']['public_origin'])
        self.assertEqual(project['match'], {'label': 'app'})
        self.assertEqual(config.ProjectsConfig.model_validate(wire), model)
        self.assertEqual(config.ProjectsConfig.model_validate_json(model.model_dump_json(by_alias=True)), model)
        self.assertEqual(model.model_dump(by_alias=True, exclude_unset=True), data)
        for mode in ('validation', 'serialization'):
            schema = config.ProjectsConfig.model_json_schema(by_alias=True, mode=mode)
            self.assertEqual(schema['properties']['default_project']['type'], 'string')
            self.assertNotIn('default_project', schema['required'])
        for override in ({'match': None}, {'match': {'label': None}}, {'defaults': {'hosts': None}},
                         {'hosts': {'laptop': {'platform': 'macos', 'preview': None}}},
                         {'hosts': {'laptop': {'platform': 'macos', 'preview': {
                             'exposure_mode': 'local', 'path_prefix': None}}}}):
            invalid = copy.deepcopy(data)
            invalid['projects']['app'].update(override)
            with self.subTest(override=override), self.assertRaises(ValidationError):
                config.ProjectsConfig.model_validate(invalid)

    def test_defaults_and_field_by_field_precedence(self):
        self.assertEqual(config.resolve_config().daemon.model_dump(),
                         {'connect_timeout_ms': 500, 'request_timeout_ms': 5000})
        data = {'daemon': {'connect_timeout_ms': 1000, 'request_timeout_ms': 10000}}
        env = {'EVOLIS_DAEMON_CONNECT_TIMEOUT_MS': '250', 'EVOLIS_DAEMON_REQUEST_TIMEOUT_MS': '9000',
               'UNRELATED_TOKEN': SENTINEL}
        self.assertEqual(config.resolve_config(yaml=data).daemon.connect_timeout_ms, 1000)
        self.assertEqual(config.resolve_config(yaml=data, env=env).daemon.connect_timeout_ms, 250)
        self.assertEqual(config.resolve_config(yaml=data, env=env, cli={'connect_timeout_ms': 75}).daemon.model_dump(),
                         {'connect_timeout_ms': 75, 'request_timeout_ms': 9000})
        self.assertEqual(data['daemon']['connect_timeout_ms'], 1000)
        for args in ({'yaml': {'daemon': {'connect_timeout_ms': True}}}, {'cli': {'connect_timeout_ms': '12'}},
                     {'cli': {'unknown': SENTINEL}}, {'yaml': {'daemon': {'password': SENTINEL}}},
                     {'env': {'EVOLIS_DAEMON_CONNECT_TIMEOUT_MS': SENTINEL}},
                     {'env': {'EVOLIS_DAEMON_REQUEST_TIMEOUT_MS': '120001'}}):
            with self.subTest(kind=next(iter(args))), self.assertRaises(ValueError) as caught:
                config.resolve_config(**args)
            self.assertNotIn(SENTINEL, str(caught.exception))

    def test_registry_matches_existing_json_yaml_and_membership(self):
        self.assertEqual(config.ProjectsConfig.model_validate({'projects': {}}).projects, {})
        data = YAML(typ='safe').load(REGISTRY)
        model = config.ProjectsConfig.model_validate(data)
        self.assertEqual(model.model_dump(by_alias=True, exclude_unset=True), data)
        model.require_registered({'example/app', 'local:docs', 'example/other'})
        with self.assertRaisesRegex(ValueError, 'unregistered repository'):
            model.require_registered({'example/app', 'example/other'})
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            directory = root / 'evolis'
            directory.mkdir()
            (directory / 'projects.yaml').write_text(REGISTRY, encoding='utf-8')
            loaded = load_projects(root)
            self.assertEqual(loaded[0]['default_project'], model.default_project)
            for issue in ({'identifier': 'demo-123'}, {'routing_title': 'demo | title'},
                          {'routing_labels': ['DEMO-DOCS']},
                          {'routing_project_id': '8d6da58d-776f-4b96-84ef-d43544988fb1'}):
                self.assertEqual(matched_projects(loaded, issue), ('app',))
            (directory / 'projects.json').write_text(json.dumps(data), encoding='utf-8')
            with self.assertRaisesRegex(WorkspaceError, 'Configure only one'):
                load_projects(root)
            (directory / 'projects.yaml').unlink()
            self.assertEqual(load_projects(root), loaded)

    def test_registry_rejects_dangling_and_invalid_fields(self):
        data = YAML(typ='safe').load(REGISTRY)
        variants = [{'default_project': 'missing'}, {'default_project': None}]
        for row in ({'defaults': {'repositories': 'missing'}}, {'match': {'issue_prefix': []}},
                    {'match': {'multica_project_id': 'bad-id'}}, {'match': {'issue_prefix': 'DEMO-1'}},
                    {'match': {'title_prefix': ['']}}, {'match': {'unknown': 'value'}},
                    {'repository_auth': {'example/app': SENTINEL}}, {'secret_material': SENTINEL}):
            projects = copy.deepcopy(data['projects'])
            projects['app'].update(row)
            variants.append({'projects': projects})
        for variant in variants:
            with self.assertRaises(ValidationError) as caught:
                config.ProjectsConfig.model_validate({**data, **variant})
            self.assertNotIn(SENTINEL, str(caught.exception))


GRANT = {'scope': 'run', 'run_id': CONTEXT['run_id'], 'task': 'publish', 'tool': 'status',
         'secret': 'GH_TOKEN', 'expires_at': '2028-04-01T13:30:00+01:00', 'max_uses': 2}


class SecretContractTest(unittest.TestCase):
    def test_scope_bounds_receipt_and_audit_are_metadata_only(self):
        for scope, subject in (('run', {}), ('project', {'project': 'app'}), ('profile', {})):
            grant = secrets.GrantRequest.model_validate_json(json.dumps({**GRANT, **subject, 'scope': scope}))
            self.assertEqual(grant.expires_at.isoformat(), '2028-04-01T12:30:00+00:00')
            receipt = secrets.SecretGrant(grant_id='grant-1', request=grant)
            self.assertEqual(secrets.SecretGrant.model_validate_json(receipt.model_dump_json()), receipt)
            audit = secrets.SecretUsed.model_validate_json(json.dumps({
                'event': 'secret_used', 'grant_id': receipt.grant_id, 'scope': scope,
                'run_id': CONTEXT['run_id'], 'task': 'publish', 'tool': 'status', 'secret': 'GH_TOKEN',
                'used_at': '2028-04-01T11:00:00Z', 'use_number': 2}))
            self.assertEqual(set(audit.model_dump()), {'event', 'grant_id', 'scope', 'run_id', 'task', 'tool',
                                                       'secret', 'used_at', 'use_number'})
            self.assertEqual(secrets.SecretError(code='expired').model_dump(), {'code': 'expired'})

    def test_invalid_scopes_limits_and_secret_material_are_refused(self):
        for invalid in ({'scope': 'project'}, {'scope': 'profile', 'project': 'app'}, {'run_id': None}, {'project': 'app'},
                        {'expires_at': '2028-04-01T12:30:00'}, {'expires_at': 1800000000},
                        {'max_uses': 0}, {'max_uses': True}, {'secret': 'EVOLIS_SECRET_MASTER_KEY'},
                        {'secret': SENTINEL}, {'value': SENTINEL}):
            with self.subTest(fields=list(invalid)), self.assertRaises(ValidationError) as caught:
                secrets.GrantRequest.model_validate_json(json.dumps({**GRANT, **invalid}))
            self.assertNotIn(SENTINEL, str(caught.exception))
        for model, data in ((secrets.SecretError, {'code': 'expired', 'message': SENTINEL}),
                            (secrets.SecretUsed, {'event': 'secret_used', 'grant_id': 'g', 'scope': 'run',
                                                   'run_id': CONTEXT['run_id'], 'task': 'publish', 'tool': 'status',
                                                   'secret': 'GH_TOKEN', 'use_number': 1,
                                                   'used_at': '2028-04-01T11:00:00Z', 'value': SENTINEL})):
            with self.assertRaises(ValidationError) as caught:
                model.model_validate_json(json.dumps(data))
            self.assertNotIn(SENTINEL, str(caught.exception))


if __name__ == '__main__':
    unittest.main()
