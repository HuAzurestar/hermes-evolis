"""POLA-240 transport guards and selected-Profile integration projections."""

# ruff: noqa: PT009 -- Keep unittest assertions consistent with the local test suite.
import asyncio
import json
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from fastapi import FastAPI

from evolis.connectors.git.workspace import REPOSITORIES
from evolis.connectors.multica import multica_integration as backend
from evolis.contracts.dashboard import openapi_document
from evolis.contracts.dashboard_extensions import ExtensionInventory
from evolis.contracts.dashboard_integrations import (
    IntegrationProviders,
    MulticaAgents,
    MulticaConnectionRequest,
    MulticaConnectionTest,
    MulticaWorkspaceRequest,
    MulticaWorkspaces,
)
from evolis.surfaces.dashboard.dashboard_runs import ProfileViews
from evolis.surfaces.dashboard_api import read_extensions, read_integrations, routes, validation

_BASE = '/api/v1/profiles/'
_TEMPLATE = _BASE + '{profile}'
_AUTH = {'X-Evolis-Operator-Proxy': 'fixture-proxy', 'X-Evolis-CSRF': 'fixture-csrf',
         'Origin': 'https://fixture.example'}
_ALLOWED = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
_BLOCKED = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
_AGENT = 'cccccccc-cccc-cccc-cccc-cccccccccccc'
_REJECTED_AUTH_INPUT = 'fixture-raw-credential'


def _seed(root, path, text):
    path = root / path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    return path


class _Reply:
    def __init__(self, status, body):
        self.status_code = status
        self.text = body.decode()

    def json(self):
        return json.loads(self.text)


class _Client:
    """Minimal ASGI fixture so the tests do not add a runtime HTTPX dependency."""

    def __init__(self, app):
        self.app = app

    def get(self, path, headers=None):
        return self.request('GET', path, headers or {}, b'')

    def post(self, path, headers, json):
        return self.request('POST', path, headers, _encode(json))

    def request(self, method, target, headers, body):
        path, _, query = target.partition('?')
        headers = {'host': 'fixture.local', 'content-type': 'application/json',
                   'content-length': str(len(body)), **headers}
        scope = {'type': 'http', 'method': method, 'scheme': 'http', 'path': path, 'query_string': query.encode(),
                 'client': ('127.0.0.1', 12345),
                 'headers': [(k.lower().encode(), v.encode()) for k, v in headers.items()]}
        messages = []

        async def receive():
            return {'type': 'http.request', 'body': body}

        async def send(message):
            messages.append(message)

        asyncio.run(self.app(scope, receive, send))
        return _Reply(messages[0]['status'], b''.join(message.get('body', b'') for message in messages[1:]))


def _encode(value):
    return json.dumps(value).encode()


class Pola240IntegrationTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.alpha = root / 'profiles/alpha'
        self.beta = root / 'profiles/beta'
        for home in (self.alpha, self.beta):
            _seed(home, 'config.yaml', '{}')
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        app = FastAPI()
        app.state.dashboard = SimpleNamespace(
            authority='fixture.local', operator_proxy_token=_AUTH['X-Evolis-Operator-Proxy'],
            run_action_token=_AUTH['X-Evolis-CSRF'],
            public_action_origin='https://fixture.example', url='http://fixture.local',
            run_views=ProfileViews(root, 'alpha'),
        )
        app.include_router(routes.router)
        installed = {getattr(route, 'path', None) for route in app.routes}
        # Exercise the shared transport guards and the real service handlers. The parent delivery
        # owns production registration; supply extension parameter metadata here until it lands.
        extension_path = _TEMPLATE + '/extensions'
        if extension_path not in validation._OPERATIONS:
            contexts.enter_context(patch.dict(validation._OPERATIONS, {
                extension_path: validation._OPERATIONS[_TEMPLATE + '/integrations/providers'],
            }))
        for suffix, handler, result, operator in (
            ('/extensions', read_extensions.get_extensions, ExtensionInventory, True),
            ('/integrations/providers', read_integrations.get_integration_providers, IntegrationProviders, False),
        ):
            path = _TEMPLATE + suffix
            if path not in installed:
                endpoint = routes._read_endpoint(path, handler, result, operator=operator)
                app.add_api_route(path, endpoint, methods=['GET'])
        for action, handler, body, result in (
            ('test', read_integrations.check_multica_connection, MulticaConnectionRequest, MulticaConnectionTest),
            ('workspaces', read_integrations.discover_multica_workspaces, MulticaConnectionRequest, MulticaWorkspaces),
            ('agents', read_integrations.discover_multica_agents, MulticaWorkspaceRequest, MulticaAgents),
        ):
            path = _TEMPLATE + '/integrations/multica/' + action
            if path not in installed:
                app.add_api_route(path, routes._write_endpoint(path, handler, body, result, 200), methods=['POST'])
        self.client = _Client(app)

    def _multica(self, action, payload, *, profile='alpha', headers=_AUTH):
        return self.client.post(_BASE + profile + '/integrations/multica/' + action, headers=headers, json=payload)

    def test_only_authorized_saved_profile_and_workspace_reach_provider(self):
        backend.save_config(self.alpha, {'enabled': True, 'default_connection': 'primary', 'connections': {
            'primary': {'label': 'Primary', 'server_url': 'https://provider.example',
                        'auth': {'type': 'cli_profile', 'cli_profile': 'test-reference'},
                        'workspace_policy': 'allowlist', 'allowed_workspace_ids': [_ALLOWED]},
        }})
        saved = self.alpha / backend.CONFIG
        before = saved.read_bytes()
        select = {'connection': 'primary'}
        with (patch.object(backend, '_read_json') as provider,
              patch.object(backend, 'generic_child_env', return_value={})):
            for headers in ({}, {**_AUTH, 'Origin': 'https://wrong.example'},
                            {**_AUTH, 'X-Evolis-CSRF': 'wrong'}, {**_AUTH, 'X-Evolis-Operator-Proxy': 'wrong'}):
                self.assertEqual(self._multica('test', select, headers=headers).status_code, 403)
            self.assertEqual(self._multica('test', select, profile='missing').status_code, 404)
            self.assertEqual(self._multica('test', select, profile='beta').status_code, 409)
            self.assertEqual(self._multica('test', {'connection': 'missing'}).status_code, 404)
            self.assertEqual(self._multica('test', {**select, 'server_url': 'https://wrong.example'}).status_code, 400)
            self.assertEqual(self._multica('agents', {**select, 'workspace_id': _BLOCKED}).status_code, 403)
            self.assertEqual(self._multica('agents', {**select, 'workspace_id': 'NOT-A-UUID'}).status_code, 400)
            provider.assert_not_called()
            workspaces = [{'id': _ALLOWED, 'slug': 'sample', 'name': '/private/display/path',
                           'is_default': True, 'extra': 'omit-me'},
                          {'id': _BLOCKED, 'slug': 'outside', 'name': 'Outside'}]
            provider.return_value = workspaces
            tested = self._multica('test', select)
            self.assertEqual((tested.status_code, tested.json()), (200, {'ok': True, 'workspace_count': 1}))
            listed = self._multica('workspaces', select)
            self.assertEqual((listed.status_code, listed.json()), (200, {'workspaces': [
                {'id': _ALLOWED, 'slug': 'sample', 'name': None, 'is_default': True},
            ]}))
            provider.side_effect = [workspaces, [
                {'id': _AGENT, 'workspace_id': _ALLOWED, 'name': 'Agent', 'status': 'idle', 'platform': 'Linux',
                 'credentials': 'omit-me'},
            ]]
            agents = self._multica('agents', {**select, 'workspace_id': _ALLOWED})
            self.assertEqual((agents.status_code, agents.json()), (200, {'workspace_id': _ALLOWED, 'agents': [
                {'id': _AGENT, 'name': 'Agent', 'status': 'idle', 'online': None, 'platform': 'linux'},
            ]}))
            self.assertEqual(provider.call_args.args[0][1:], [
                '--profile', 'test-reference', '--server-url', 'https://provider.example', '--workspace-id',
                _ALLOWED, 'agent', 'list', '--output', 'json',
            ])
            provider.side_effect = backend.MulticaReadFailure('invalid_response')
            failed = self._multica('test', select)
            self.assertEqual(failed.status_code, 503)
            self.assertNotIn('invalid_response', failed.text)
        self.assertEqual(saved.read_bytes(), before)
        self.assertFalse((self.beta / backend.CONFIG).exists())

    def test_settings_save_accepts_only_a_key_reference(self):
        path = _BASE + 'alpha/integrations/configuration'
        self.assertEqual(self.client.get(path).status_code, 403)
        response = self.client.get(path, headers=_AUTH)
        self.assertEqual(response.status_code, 200)
        revision = response.json()['revision']
        auth = {'type': 'env', 'env_var': 'FIXTURE_MULTICA_KEY'}
        connection = {'label': 'Primary', 'server_url': 'https://provider.example', 'auth': auth}
        config = {'enabled': True, 'default_connection': 'primary', 'connections': {'primary': connection}}

        def save():
            body = {'revision': revision, 'settings_json': json.dumps(config)}
            return self.client.post(path, headers=_AUTH, json=body)

        with patch.object(backend, 'credential_available', side_effect=AssertionError('do not resolve a reference')):
            auth['token'] = _REJECTED_AUTH_INPUT
            invalid = save()
            self.assertEqual(invalid.status_code, 400)
            self.assertNotIn(auth.pop('token'), invalid.text)
            self.assertFalse((self.alpha / backend.CONFIG).exists())
            saved = save()
            self.assertEqual(saved.status_code, 200)
            reloaded = self.client.get(path, headers=_AUTH)
            self.assertEqual(saved.json(), reloaded.json())
            loaded = json.loads(reloaded.json()['settings_json'])
            self.assertEqual(loaded['connections']['primary']['auth'], auth)
            self.assertNotIn('_connection_ids', loaded)
            self.assertEqual(save().status_code, 409)
        self.assertFalse((self.beta / backend.CONFIG).exists())

    def test_provider_status_distinguishes_registry_and_cli_without_contacts(self):
        _seed(self.alpha, REPOSITORIES, json.dumps({'repositories': [
            {'repository': 'org/repo', 'repo_dir': 'private-src', 'workspace_root': 'private-worktrees'},
            {'repository': 'local:fixture', 'repo_dir': 'local-src', 'workspace_root': 'local-worktrees'},
        ]}))
        fixture_bins = {'gh': '/private/bin'}
        with patch.object(read_integrations.shutil, 'which', side_effect=fixture_bins.get):
            alpha = self.client.get(_BASE + 'alpha/integrations/providers')
            beta = self.client.get(_BASE + 'beta/integrations/providers')
        self.assertEqual((alpha.status_code, beta.status_code), (200, 200))
        data = alpha.json()
        self.assertEqual((data['github_registry'], data['github_repository_count']), ('configured', 1))
        self.assertTrue(data['github_cli_detected'])
        self.assertEqual(data['s3'], 'reserved')
        for name in ('hermes', 'claude_code', 'pi'):
            self.assertEqual(data[name], {'adapter': 'implemented', 'local_cli': 'not_detected'})
        for name in ('codex', 'antigravity'):
            self.assertEqual(data[name], {'adapter': 'reserved', 'local_cli': 'not_checked'})
        self.assertEqual(beta.json()['github_registry'], 'not_present')
        self.assertIsNone(beta.json()['github_repository_count'])
        self.assertNotIn('/private', alpha.text)
        self.assertNotIn('org/repo', alpha.text)

    def test_extensions_are_scoped_to_profile_and_only_export_metadata(self):
        path = _seed(self.alpha, 'config.yaml', '''
agent: {system_prompt: PRIVATE_PROMPT_BODY}
display: {personality: PRIVATE_PERSONALITY}
skills:
  disabled: [disabled-skill]
  create_dir: local-create
  external_dirs: [local-extra, ../beta/skills]
plugins:
  enabled: [local-plugin, disabled-plugin]
  disabled: [disabled-plugin]
mcp_servers:
  remote: {url: 'https://PRIVATE_MCP_URL', headers: {Authorization: PRIVATE_MCP_HEADER}}
  local: {command: /PRIVATE_COMMAND, args: [PRIVATE_ARGUMENT], enabled: false}
hooks:
  pre_tool_call: [{command: /PRIVATE_HOOK_COMMAND}]
  outbound: [{url: 'https://PRIVATE_HOOK_URL'}]
''')
        original = path.read_bytes()
        _seed(self.alpha, 'SOUL.md', 'PRIVATE_SOUL_BODY')
        _seed(self.alpha, 'skills/category/local-folder/SKILL.md', '---\nname: local-skill\n---\nPRIVATE_SKILL_BODY')
        _seed(self.alpha, 'skills/disabled-skill/SKILL.md', 'PRIVATE_DISABLED_SKILL')
        _seed(self.alpha, 'local-create/local-skill/SKILL.md', 'shadowed')
        _seed(self.alpha, 'local-extra/extra-skill/SKILL.md', 'external declaration')
        _seed(self.beta, 'skills/beta-skill/SKILL.md', 'other profile')
        (self.alpha / 'skills' / 'linked-folder').symlink_to(self.beta / 'skills/beta-skill', target_is_directory=True)
        for plugin in ('local-plugin', 'disabled-plugin'):
            _seed(self.alpha, f'plugins/{plugin}/plugin.yaml', f'''name: {plugin}
provides_tools: [{plugin}-tool]
provides_hooks: [post_tool_call]
requires_env: [PRIVATE_PLUGIN_ENV]
''')
            _seed(self.alpha, f'plugins/{plugin}/__init__.py', 'raise RuntimeError("must not import")')
        _seed(self.alpha, 'hooks/custom/HOOK.yaml', 'events: [startup]\nprivate: PRIVATE_HOOK_MANIFEST')
        _seed(self.alpha, 'hooks/custom/handler.py', 'raise RuntimeError("must not import")')
        endpoint = _BASE + 'alpha/extensions'
        self.assertEqual(self.client.get(endpoint).status_code, 403)
        response = self.client.get(endpoint, headers=_AUTH)
        other = self.client.get(_BASE + 'beta/extensions', headers=_AUTH)
        self.assertEqual((response.status_code, other.status_code), (200, 200))
        data = response.json()
        self.assertEqual(data['prompt'], {'identity': 'profile_soul', 'system_prompt_configured': True,
                                          'personality_selected': True})
        self.assertEqual(data['skills'], [{'name': 'extra-skill', 'source': 'external_dir'},
                                          {'name': 'local-skill', 'source': 'profile'}])
        self.assertTrue(data['uninspected_skill_sources'])
        self.assertTrue(data['builtin_task_tools'])
        self.assertEqual(data['custom_tools'], [{'plugin': 'local-plugin', 'name': 'local-plugin-tool'}])
        self.assertEqual(data['mcp_servers'], [{'name': 'local', 'transport': 'stdio', 'enabled': False},
                                               {'name': 'remote', 'transport': 'http', 'enabled': True}])
        self.assertEqual({(row['source'], row['name'], row['event_count']) for row in data['hooks']}, {
            ('gateway', 'custom', 1), ('plugin', 'local-plugin', 1), ('shell', 'pre_tool_call', 1),
            ('outbound', 'outbound', 1),
        })
        self.assertEqual(other.json()['skills'], [{'name': 'beta-skill', 'source': 'profile'}])
        self.assertEqual(other.json()['prompt']['identity'], 'builtin_fallback')
        self.assertNotIn('PRIVATE_', response.text)
        self.assertNotIn(str(self.alpha), response.text)
        self.assertEqual(path.read_bytes(), original)

    def test_aliased_profile_settings_and_invalid_config_do_not_leak(self):
        _seed(self.beta, 'config.yaml', 'mcp_servers: {beta-only: {command: run}}')
        config = self.alpha / 'config.yaml'
        config.unlink()
        config.symlink_to(self.beta / 'config.yaml')
        for alias in (True, False):
            if not alias:
                config.unlink()
                _seed(self.alpha, 'config.yaml', 'PRIVATE_PARSE_CONTENT: [')
            response = self.client.get(_BASE + 'alpha/extensions', headers=_AUTH)
            self.assertEqual(response.status_code, 503)
            self.assertNotIn('beta-only', response.text)
            self.assertNotIn('PRIVATE_PARSE_CONTENT', response.text)

    def test_operator_post_contract_keeps_transport_guards_and_no_query_params(self):
        paths = openapi_document()['paths']
        for action in ('test', 'workspaces', 'agents'):
            methods = paths[_TEMPLATE + '/integrations/multica/' + action]
            self.assertEqual(set(methods), {'post'})
            operation = methods['post']
            self.assertEqual(operation['security'], [{'DashboardCsrf': []}])
            self.assertEqual([p['name'] for p in operation['parameters']], ['profile'])
