"""HTTP UI integration tests; set EVOLIS_TEST_BROWSER=1 for Playwright Chromium."""

from contextlib import ExitStack
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit

from evolis import development_entry, multica_integration, workspace
import test_dashboard_runs


WORKSPACE = '11111111-1111-4111-8111-111111111111'
OTHER_WORKSPACE = '22222222-2222-4222-8222-222222222222'
AGENT = '33333333-3333-4333-8333-333333333333'
RUNTIME = '44444444-4444-4444-8444-444444444444'
UNKNOWN_AGENT = '55555555-5555-4555-8555-555555555555'
PROJECT = '66666666-6666-4666-8666-666666666666'
ISSUE = '77777777-7777-4777-8777-777777777777'
SYNTHETIC_TOKEN = 'local-ui-fixture-token'
UNRELATED_COOKIE = 'other_local_app=dashboard-test'
OPAQUE_DEVICE = 'linux-hostname-should-not-be-interpreted-or-printed'
AGENT_NAME = '<QA & Test>'
ROUTE = '/p/evolis/integrations'


class IntegrationFixture(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.base = Path(stack.enter_context(TemporaryDirectory())).resolve()
        self.root = self.base / 'profiles/evolis'
        self.other = self.base / 'profiles/delivery'
        for root in (self.root, self.other):
            root.mkdir(parents=True)
            (root / 'config.yaml').touch()
        self.calls = []
        stack.enter_context(patch.dict(os.environ, {'UI_FIXTURE_TOKEN': SYNTHETIC_TOKEN}))
        os.environ.pop('MULTICA_CLI_PATH', None)
        stack.enter_context(patch.object(multica_integration, '_read_json', side_effect=self.read_cli))
        self.url = stack.enter_context(test_dashboard_runs.serving(data_root=self.base, initial_profile='evolis'))

    def read_cli(self, command, env):
        # Only the external CLI transport is replaced; persistence, validation,
        # allowlisting and Workspace/Agent/runtime projection run in production code.
        operation = tuple(command[-4:-2])
        self.calls.append(operation)
        self.assertEqual(command[-2:], ['--output', 'json'])
        if '--profile' in command:
            self.assertEqual(command[command.index('--profile') + 1], 'qa-cli')
            self.assertNotIn('MULTICA_TOKEN', env)
        else:
            self.assertEqual(env.get('MULTICA_TOKEN'), SYNTHETIC_TOKEN)
            self.assertNotIn('UI_FIXTURE_TOKEN', env)
        self.assertNotIn(SYNTHETIC_TOKEN, command)
        self.assertEqual(command[command.index('--server-url') + 1], 'https://multica.example.test')
        if operation == ('workspace', 'list'):
            return {'workspaces': [
                {'id': WORKSPACE, 'slug': 'qa', 'name': 'QA Team', 'api_token': SYNTHETIC_TOKEN},
                {'id': OTHER_WORKSPACE, 'slug': 'excluded', 'name': 'Excluded Team'},
            ]}
        self.assertEqual(command[command.index('--workspace-id') + 1], WORKSPACE)
        if operation == ('agent', 'list'):
            return {'agents': [
                {'id': AGENT, 'name': AGENT_NAME, 'workspace_id': WORKSPACE,
                 'runtime_id': RUNTIME, 'status': 'idle', 'token': SYNTHETIC_TOKEN},
                {'id': UNKNOWN_AGENT, 'name': 'Unknown platform', 'workspace_id': WORKSPACE,
                 'device_info': OPAQUE_DEVICE, 'metadata': {'hostname': OPAQUE_DEVICE}},
            ]}
        if operation == ('runtime', 'list'):
            return {'runtimes': [{'id': RUNTIME, 'workspace_id': WORKSPACE, 'status': 'online', 'os': 'darwin'}]}
        self.fail('Dashboard sent an unexpected CLI operation')

    def config(self):
        return multica_integration.load_config(self.root)

    def repo(self, slug):
        path = self.base / slug.replace('/', ' ')
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith('GIT_')}
        subprocess.run(['git', 'init', '-q', str(path)], env=env, check=True)
        subprocess.run(['git', 'remote', 'add', 'origin', f'https://github.com/{slug}.git'],
                       cwd=path, env=env, check=True)
        return path

    def seed(self, *, enabled=True):
        multica_integration.save_config(self.root, {
            'enabled': enabled, 'default_connection': 'qa',
            'connections': {'qa': {
                'label': 'QA', 'server_url': 'https://multica.example.test',
                'auth': {'type': 'cli_profile', 'cli_profile': 'qa-cli'},
                'workspace_policy': 'allowlist', 'allowed_workspace_ids': [WORKSPACE], 'roles': {},
                'defaults': {WORKSPACE: {'repository': 'qa/test'}},
                'cli_path': str(self.root / 'fixture-cli'),
            }},
        })


class IntegrationHTTPTests(IntegrationFixture):
    def request(self, path=ROUTE, body=None, headers=None, *, url=None):
        target = urlsplit(url or self.url)
        assert target.hostname is not None
        conn = HTTPConnection(target.hostname, target.port, timeout=5)
        try:
            conn.request('GET' if body is None else 'POST', path, body, headers or {})
            response = conn.getresponse()
            return response.status, response.read().decode('utf-8')
        finally:
            conn.close()

    def form_headers(self):
        return {'Origin': self.url, 'Content-Type': 'application/x-www-form-urlencoded',
                'Sec-Fetch-Site': 'same-origin'}

    def token(self):
        status, html = self.request()
        self.assertEqual(status, 200)
        self.assertIn('集成配置', html)
        match = re.search(r'name="token" value="([^"]+)"', html)
        assert match is not None
        return match[1]

    def post(self, token, action, **fields):
        return self.request(body=urlencode(dict(token=token, action=action, **fields)), headers=self.form_headers())

    def test_profile_routes_and_read_only_modes(self):
        self.assertIn(f'href="{ROUTE}"', self.request('/')[1])
        self.assertIn('尚未配置连接', self.request('/p/delivery/integrations')[1])
        self.assertEqual(404, self.request('/p/unknown/integrations')[0])
        for args, kwargs in (((), {}), ((self.root,), {'platform_preview': True})):
            with self.subTest(args=args), test_dashboard_runs.serving(*args, **kwargs) as url:
                self.assertEqual(404, self.request('/integrations', url=url)[0])
        self.assertFalse((self.root / multica_integration.CONFIG).exists())
        self.assertFalse(self.calls)

    def test_writes_require_loopback_host_exact_origin_token_and_form_schema(self):
        token = self.token()
        fields = urlencode({'token': token, 'action': 'settings', 'enabled': '1', 'default_connection': ''})
        for headers, payload, status in (
            ({'Host': 'different.example.test'}, fields, 403),
            ({'Origin': 'https://different.example.test'}, fields, 403),
            ({'Sec-Fetch-Site': 'same-site'}, fields, 403),
            ({'Content-Type': 'application/json'}, fields, 400),
            ({'Authorization': 'Bearer ' + SYNTHETIC_TOKEN, 'Cookie': UNRELATED_COOKIE}, fields, 400),
            ({'Proxy-Authorization': 'Bearer ' + SYNTHETIC_TOKEN, 'Cookie': UNRELATED_COOKIE}, fields, 400),
            ({'Origin': 'http://127.0.0.1:1', 'Cookie': UNRELATED_COOKIE}, fields, 403),
            ({'Cookie': UNRELATED_COOKIE}, fields.replace(token, 'invalid'), 403),
            ({}, fields.replace(token, 'invalid'), 403),
            ({}, fields + '&enabled=1', 400),
            ({}, fields + '&token_value=' + SYNTHETIC_TOKEN, 400),
        ):
            with self.subTest(headers=headers, expected=status):
                actual, content = self.request(body=payload, headers=self.form_headers() | headers)
                self.assertEqual(status, actual)
                self.assertNotIn(SYNTHETIC_TOKEN, content)
        only_content_type = {'Content-Type': self.form_headers()['Content-Type']}
        self.assertEqual((403, ''), self.request(body=fields, headers=only_content_type))
        self.assertEqual((404, ''), self.request('/integrations', body=fields, headers=self.form_headers()))
        self.assertFalse((self.root / multica_integration.CONFIG).exists())
        self.assertFalse(self.calls)
        self.assertIn('Events (0)', self.request('/requests')[1])

    def test_unrelated_cookie_is_ignored_on_authorized_form_post(self):
        headers = self.form_headers() | {'Cookie': UNRELATED_COOKIE}
        fields = dict(token=self.token(), action='settings', default_connection='', enabled='1')
        status, html = self.request(body=urlencode(fields), headers=headers)
        self.assertEqual(status, 200)
        self.assertNotIn(UNRELATED_COOKIE, html)
        self.assertNotIn(UNRELATED_COOKIE, (self.root / multica_integration.CONFIG).read_text())
        self.assertTrue(self.config()['enabled'])
        self.assertIn('Events (0)', self.request('/requests')[1])

    def test_invalid_role_names_are_rejected_before_discovery_or_save(self):
        self.seed()
        token = self.token()
        path = self.root / multica_integration.CONFIG
        before = path.read_bytes()
        for role in ('Reviewer', 'review.er', 'review_er', '2reviewer', 'a' * 65, ' reviewer'):
            with self.subTest(role=role):
                status, _ = self.post(token, 'bind', connection='qa', workspace=WORKSPACE, agent=AGENT,
                                      role=role, platform='')
                self.assertEqual(status, 400)
        self.assertFalse(self.calls)
        self.assertEqual(path.read_bytes(), before)

    def test_default_cli_login_and_credential_availability_without_value_echo(self):
        token = self.token()
        fields = dict(connection='qa', label='QA', server_url='https://multica.example.test',
                      cli_profile='', cli_path='', env_var='', workspace_policy='all', allowed_workspace_ids='')
        status, html = self.post(token, 'create', auth_type='cli_profile', **fields)
        self.assertEqual(status, 200)
        self.assertEqual(self.config()['connections']['qa']['auth'], {'type': 'cli_profile'})
        self.assertIn('留空使用 CLI 默认登录', html)
        self.assertIn('name="cli_path" value=""', html)
        self.assertNotIn('当前凭据状态', html)
        fields['env_var'] = 'UI_FIXTURE_TOKEN'
        status, html = self.post(token, 'update', auth_type='env', **fields)
        self.assertEqual(status, 200)
        self.assertIn('当前凭据状态：已检测到', html)
        self.assertNotIn(SYNTHETIC_TOKEN, html)
        for index, unavailable in enumerate(('', '   ', SYNTHETIC_TOKEN + '\n')):
            with self.subTest(case=index), patch.dict(os.environ, {'UI_FIXTURE_TOKEN': unavailable}):
                status, html = self.request()
                self.assertEqual(status, 200)
                self.assertIn('当前凭据状态：未检测到可用凭据', html)
                self.assertNotIn(SYNTHETIC_TOKEN, html)
        self.assertFalse(self.calls)

    def test_connection_edit_preserves_defaults_and_role_bindings(self):
        self.seed()
        token = self.token()
        status, html = self.post(token, 'bind', connection='qa', workspace=WORKSPACE, agent=AGENT,
                                 role='reviewer', platform='')
        self.assertEqual(200, status)
        self.assertIn('已保存本机配置', html)
        self.assertIn('&lt;QA &amp; Test&gt;', html)
        self.assertNotIn(SYNTHETIC_TOKEN, html)
        original = self.config()['connections']['qa']
        self.assertEqual(original['roles'][WORKSPACE]['reviewer'],
                         {'agent_id': AGENT, 'platform': 'macos', 'label': AGENT_NAME})
        fields = dict(connection='qa', label='Updated QA', server_url=original['server_url'],
                      auth_type='env', cli_profile='', cli_path=original['cli_path'],
                      env_var='UI_FIXTURE_TOKEN', workspace_policy='all',
                      allowed_workspace_ids='')
        self.assertEqual(200, self.post(token, 'update', **fields)[0])
        saved = self.config()['connections']['qa']
        self.assertEqual(saved['auth'], {'type': 'env', 'env_var': 'UI_FIXTURE_TOKEN'})
        for key in ('cli_path', 'defaults', 'roles'):
            self.assertEqual(saved[key], original[key])
        self.assertNotIn(SYNTHETIC_TOKEN, (self.root / multica_integration.CONFIG).read_text())

    def test_cli_path_update_rejects_relative_and_batch_then_clears_explicit_path(self):
        self.seed()
        token = self.token()
        fields = dict(connection='qa', label='QA', server_url='https://multica.example.test', auth_type='cli_profile',
                      cli_profile='qa-cli', env_var='', workspace_policy='all', allowed_workspace_ids='')
        path = self.root / multica_integration.CONFIG
        original = path.read_bytes()
        for rejected in (SYNTHETIC_TOKEN, str(self.base / (SYNTHETIC_TOKEN + '.cmd'))):
            status, html = self.post(token, 'update', cli_path=rejected, **fields)
            self.assertEqual(status, 400)
            self.assertNotIn(SYNTHETIC_TOKEN, html)
            self.assertEqual(path.read_bytes(), original)
        explicit = str(self.base / 'CLI directory' / 'multica.exe')
        self.assertEqual(self.post(token, 'update', cli_path=explicit, **fields)[0], 200)
        self.assertEqual(self.config()['connections']['qa']['cli_path'], explicit)
        with patch.dict(os.environ, {'MULTICA_CLI_PATH': str(self.base / 'unused')}):
            with patch.object(multica_integration, '_read_json', return_value=[]) as cli:
                self.assertEqual(self.post(token, 'test', connection='qa')[0], 200)
                self.assertEqual(cli.call_args.args[0][0], explicit)
        self.assertEqual(self.post(token, 'update', cli_path='', **fields)[0], 200)
        self.assertNotIn('cli_path', self.config()['connections']['qa'])
        self.assertEqual(self.config()['connections']['qa']['defaults'], {WORKSPACE: {'repository': 'qa/test'}})
        self.assertFalse(self.calls)

    def test_invalid_defaults_and_repository_forms_do_not_write_or_echo(self):
        self.seed()
        token = self.token()
        multica = self.root / multica_integration.CONFIG
        before = multica.read_bytes()
        path = self.repo('qa/actual')
        repository = dict(repository='qa/actual', repo_dir=str(path), workspace_root=str(self.base / 'trees'),
                          default_workflow='')
        for fields, expected in ((repository | {'repository': 'qa/wrong'}, 400),
                                 (repository | {'workspace_root': str(path / 'trees')}, 400),
                                 (repository | {'repo_dir': str(path / SYNTHETIC_TOKEN)}, 400),
                                 (repository | {'allow_merge': 'true'}, 400),
                                 (repository | {'password': SYNTHETIC_TOKEN}, 400)):
            with self.subTest(fields=fields):
                status, html = self.post(token, 'repository-create', **fields)
                self.assertEqual(expected, status)
                self.assertNotIn(SYNTHETIC_TOKEN, html)
        for request_body, headers in (
                (urlencode(dict(token='wrong', action='repository-create', **repository)), self.form_headers()),
                (urlencode(dict(token=token, action='repository-create', **repository)),
                 self.form_headers() | {'Origin': 'http://127.0.0.1:1'})):
            self.assertEqual(403, self.request(body=request_body, headers=headers)[0])
        for fields in (dict(workspace=WORKSPACE, project_id=SYNTHETIC_TOKEN, repository='qa/actual'),
                       dict(workspace=OTHER_WORKSPACE, project_id='', repository='qa/actual'),
                       dict(workspace=WORKSPACE, project_id='', repository=f'https://{SYNTHETIC_TOKEN}@github.com/x/y')):
            status, html = self.post(token, 'default-save', connection='qa', **fields)
            self.assertEqual(400, status)
            self.assertNotIn(SYNTHETIC_TOKEN, html)
        self.assertFalse((self.root / workspace.REPOSITORIES).exists())
        self.assertEqual(multica.read_bytes(), before)
        self.assertFalse(self.calls)

    def test_repository_merge_policy_is_per_slug_and_only_missing_file_allows_fallback(self):
        registry = self.root / 'evolis/repositories.json'
        reserved = 'qa/First'
        self.assertIsNone(workspace.repository_merge_allowed(self.root, reserved))
        token = self.token()
        source = self.repo(reserved)
        fields = dict(repository=reserved, repo_dir=str(source), workspace_root=str(self.base / 'trees'),
                      default_workflow='')
        self.assertEqual(self.post(token, 'repository-create', **fields, allow_merge='1')[0], 200)
        self.assertTrue(workspace.repository_merge_allowed(self.root, 'QA/first'))
        self.assertFalse(workspace.repository_merge_allowed(self.root, 'qa/second'))
        before = registry.read_bytes()
        self.assertEqual(self.post(token, 'repository-create', **(fields | {'repository': 'QA/FIRST'}))[0], 400)
        self.assertEqual(registry.read_bytes(), before)
        self.assertEqual(self.post(token, 'repository-update', **fields, original='qa/first')[0], 200)
        self.assertFalse(workspace.repository_merge_allowed(self.root, reserved))
        self.assertEqual(self.post(token, 'repository-delete', original='qa/first')[0], 200)
        self.assertFalse(workspace.repository_merge_allowed(self.root, reserved))
        self.assertEqual(workspace.repository_registry(self.root), {})
        without_flag = json.loads(before)
        del without_flag['repositories'][0]['allow_merge']
        registry.write_text(json.dumps(without_flag), encoding='utf-8')
        self.assertFalse(workspace.repository_merge_allowed(self.root, reserved))
        registry.write_bytes(before.replace(b'"allow_merge": true', b'"allow_merge": "true"'))
        with self.assertRaises(workspace.WorkspaceError):
            workspace.repository_merge_allowed(self.root, reserved)

    def test_local_repository_create_and_update_never_grant_delivery(self):
        source = self.base / 'local-only'
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith('GIT_')}
        subprocess.run(['git', 'init', '-q', str(source)], env=env, check=True)
        subprocess.run(['git', '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                        'commit', '-q', '--allow-empty', '-m', 'fixture'], cwd=source, env=env, check=True)
        token = self.token()
        fields = dict(repository='local:notes', repo_dir=str(source), workspace_root=str(self.base / 'trees'),
                      default_workflow='')
        self.assertEqual(self.post(token, 'repository-create', **fields)[0], 200)
        updated = fields | {'workspace_root': str(self.base / 'new-trees'), 'original': 'local:notes'}
        self.assertEqual(self.post(token, 'repository-update', **updated)[0], 200)
        registry = self.root / workspace.REPOSITORIES
        before = registry.read_bytes()
        self.assertEqual(json.loads(before)['repositories'], [{k: updated[k] for k in (
            'repository', 'repo_dir', 'workspace_root')}])
        self.assertEqual(self.post(token, 'repository-update', **updated, allow_merge='1')[0], 400)
        self.assertEqual(self.post(token, 'repository-update', **(updated | {'default_workflow': 'flow'}))[0], 400)
        self.assertEqual(registry.read_bytes(), before)

    def test_platform_choice_requires_current_agent_and_cannot_override_known_platform(self):
        self.seed()
        token = self.token()
        fields = dict(connection='qa', workspace=WORKSPACE, role='reviewer')
        for agent, platform in ((UNKNOWN_AGENT, ''), (UNKNOWN_AGENT, 'invalid'), (AGENT, 'windows'),
                                ('missing', 'windows')):
            with self.subTest(agent=agent, platform=platform):
                status, html = self.post(token, 'bind', agent=agent, platform=platform, **fields)
                self.assertEqual(400, status)
                self.assertNotIn(OPAQUE_DEVICE, html)
                self.assertEqual({}, self.config()['connections']['qa']['roles'])

    def test_write_locks_before_loading_and_refuses_config_change_during_remote_read(self):
        self.seed()
        token = self.token()
        from evolis import dashboard_multica

        writer_lock = dashboard_multica._writer_lock

        def lock_after_other_writer(path):
            self.assertEqual(path, (self.root / multica_integration.CONFIG).with_suffix('.lock'))
            latest = self.config()
            latest['connections']['qa']['label'] = 'Latest saved by another writer'
            multica_integration.save_config(self.root, latest)
            return writer_lock(path)

        with patch.object(dashboard_multica, '_writer_lock', side_effect=lock_after_other_writer):
            status, _ = self.post(token, 'settings', enabled='1', default_connection='qa')
        self.assertEqual(status, 200)
        self.assertEqual(self.config()['connections']['qa']['label'], 'Latest saved by another writer')

        def read_while_other_writer_changes_config(command, env):
            if tuple(command[-4:-2]) == ('agent', 'list'):
                latest = self.config()
                latest['connections']['qa']['label'] = 'Edited during discovery'
                multica_integration.save_config(self.root, latest)
            return self.read_cli(command, env)

        with patch.object(multica_integration, '_read_json', side_effect=read_while_other_writer_changes_config):
            status, html = self.post(token, 'bind', connection='qa', workspace=WORKSPACE, agent=AGENT,
                                     role='reviewer', platform='')
        self.assertEqual(status, 409)
        self.assertIn('配置已变化', html)
        current = self.config()['connections']['qa']
        self.assertEqual(current['label'], 'Edited during discovery')
        self.assertEqual(current['roles'], {})

    def test_read_and_validation_failures_do_not_echo_details_or_save(self):
        self.seed()
        token = self.token()
        path = self.root / multica_integration.CONFIG
        before = path.read_bytes()
        with patch.object(multica_integration, '_read_json', side_effect=ValueError(SYNTHETIC_TOKEN)):
            status, html = self.post(token, 'test', connection='qa')
        self.assertEqual(400, status)
        self.assertIn('无法读取 Multica', html)
        self.assertNotIn(SYNTHETIC_TOKEN, html)
        self.assertEqual(400, self.post(token, 'agents', connection='qa', workspace=OTHER_WORKSPACE)[0])
        self.assertFalse(self.calls)
        self.assertEqual(400, self.post(token, 'settings', enabled='1', default_connection='missing')[0])
        self.assertEqual(before, path.read_bytes())
        self.assertIn('Events (0)', self.request('/requests')[1])


@unittest.skipUnless(os.environ.get('EVOLIS_TEST_BROWSER') == '1', 'set EVOLIS_TEST_BROWSER=1 for browser tests')
class IntegrationBrowserTests(IntegrationFixture):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import expect, sync_playwright

        cls.expect = staticmethod(expect)
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        playwright = stack.enter_context(sync_playwright())
        cls.browser = playwright.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        super().setUp()
        self.page = self.browser.new_page(viewport={'width': 390, 'height': 844})
        self.addCleanup(self.page.context.close)
        self.page.set_default_timeout(5000)
        self.console_errors, self.http_errors = [], []
        self.page.on('pageerror', lambda error: self.console_errors.append(str(error)))
        self.page.on('console', lambda message: self.console_errors.append(message.type) if message.type == 'error' else None)
        self.page.on('requestfailed', lambda request: self.http_errors.append(request.failure))
        self.page.on('response', lambda response: self.http_errors.append(response.status) if response.status >= 400 else None)

    def open(self, path):
        response = self.page.goto(self.url + path)
        self.assertEqual(response.status, 200)

    def submit(self, parent, button, receipt='已保存本机配置。'):
        with self.page.expect_response(lambda response: response.url == self.url + ROUTE
                                       and response.request.method == 'POST') as pending:
            parent.get_by_role('button', name=button, exact=True).click()
        self.assertEqual(pending.value.status, 200)
        self.expect(self.page.get_by_role('status')).to_have_text(receipt)
        self.expect(self.page.get_by_role('alert')).to_have_count(0)
        return pending.value.request

    def assert_clean(self):
        self.assertEqual(self.console_errors, [])
        self.assertEqual(self.http_errors, [])
        self.assertNotIn(SYNTHETIC_TOKEN, self.page.content())
        self.assertNotIn(OPAQUE_DEVICE, self.page.content())

    def test_save_profile_specific_settings_create_edit_and_delete_connection(self):
        with test_dashboard_runs.serving() as other_url:
            self.assertNotEqual(urlsplit(other_url).port, urlsplit(self.url).port)
            self.assertEqual(self.page.goto(other_url).status, 200)
            self.page.evaluate('(cookie) => { document.cookie = cookie + "; Path=/"; }', UNRELATED_COOKIE)
        self.open('/')
        self.page.get_by_role('link', name='集成配置').click()
        self.expect(self.page).to_have_url(self.url + ROUTE)
        self.expect(self.page.get_by_role('heading', name='集成配置')).to_be_visible()
        new = self.page.locator('section').filter(has=self.page.get_by_role('heading', name='新建连接'))
        new.get_by_label('连接 ID').fill('qa')
        self.expect(new.get_by_label('显示名称')).to_have_attribute('required', '')
        new.get_by_label('显示名称').fill('QA Connection')
        new.get_by_label('服务 URL').fill('https://multica.example.test')
        cli_path = str(self.base / 'Non PATH directory' / 'multica.exe')
        new.get_by_label('Multica CLI 绝对路径').fill(cli_path)
        new.get_by_label('认证方式').select_option('env')
        new.get_by_label('凭据环境变量名称').fill('UI_FIXTURE_TOKEN')
        new.get_by_label('Workspace 范围').select_option('allowlist')
        new.get_by_label('允许的 Workspace ID', exact=False).fill(WORKSPACE)
        request = self.submit(new, '创建连接')
        self.assertIn(UNRELATED_COOKIE, request.header_value('cookie') or '')
        self.expect(self.page.get_by_text('当前凭据状态：已检测到')).to_be_visible()
        self.page.get_by_label('启用 Multica').check()
        self.page.get_by_label('默认连接').select_option('qa')
        self.submit(self.page, '保存设置')
        self.assertEqual(self.config()['default_connection'], 'qa')
        self.assertTrue(self.config()['enabled'])
        self.assertFalse((self.other / multica_integration.CONFIG).exists())
        article = self.page.get_by_role('article', name='连接 qa')
        self.submit(article, '测试连接', '连接测试成功。')
        article.get_by_label('显示名称').fill('Edited QA')
        self.submit(article, '保存连接')
        self.open(ROUTE)
        self.expect(article.get_by_label('显示名称')).to_have_value('Edited QA')
        self.expect(article.get_by_label('Multica CLI 绝对路径')).to_have_value(cli_path)
        self.assertEqual(self.config()['connections']['qa']['cli_path'], cli_path)
        self.expect(article.get_by_label('凭据环境变量名称')).to_have_value('UI_FIXTURE_TOKEN')
        self.assertLessEqual(self.page.locator('html').evaluate('(el) => el.scrollWidth'), 390)
        self.page.locator('summary').filter(has_text='evolis').click()
        self.page.get_by_role('link', name='delivery', exact=True).click()
        self.expect(self.page).to_have_url(self.url + '/p/delivery/integrations')
        self.expect(self.page.get_by_text('尚未配置连接。')).to_be_visible()
        self.expect(self.page.get_by_label('启用 Multica')).not_to_be_checked()
        self.open(ROUTE)
        self.submit(article, '删除连接及角色绑定')
        self.expect(self.page.get_by_text('尚未配置连接。')).to_be_visible()
        self.assertIsNone(self.config()['default_connection'])
        self.assertEqual(self.config()['connections'], {})
        self.assertEqual(self.calls, [('workspace', 'list')])
        self.assert_clean()

    def test_edit_defaults_and_manage_two_repositories_in_browser(self):
        self.seed()
        first = self.repo('qa/first')
        second = self.repo('qa/second')
        self.open(ROUTE)
        new = self.page.get_by_role('article', name='新建仓库登记')
        for directory, slug in ((first, 'qa/first'), (second, 'qa/second')):
            new.get_by_label('GitHub 仓库').fill(slug)
            new.get_by_label('本地 Git 仓库根目录').fill(str(directory))
            new.get_by_label('Run 工作区根目录').fill(str(self.base / 'Run trees'))
            self.expect(new.get_by_label('允许此仓库请求合并')).not_to_be_checked()
            if directory == first:
                new.get_by_label('允许此仓库请求合并').check()
                new.get_by_label('默认 Workflow ID').fill('custom-development')
            self.submit(new, '登记仓库', '已保存仓库注册表。')
        self.assertTrue(workspace.repository_merge_allowed(self.root, 'qa/first'))
        self.assertFalse(workspace.repository_merge_allowed(self.root, 'qa/second'))

        connection = self.page.get_by_role('article', name='连接 qa')
        self.submit(connection, '移除默认映射')
        mapping_form = connection.locator('form').filter(
            has=self.page.get_by_role('button', name='保存 Workspace 默认仓库', exact=True))
        mapping_form.get_by_label('Workspace ID', exact=True).fill(WORKSPACE)
        mapping_form.get_by_label('默认仓库').fill('qa/first')
        self.submit(mapping_form, '保存 Workspace 默认仓库')
        self.assertEqual(self.config()['connections']['qa']['defaults'], {WORKSPACE: {'repository': 'qa/first'}})
        mapping = connection.locator(f'div[aria-label="Workspace 默认仓库 {WORKSPACE}"]')
        mapping.get_by_label('Project ID').fill(PROJECT)
        self.submit(mapping, '更新默认仓库')
        self.open(ROUTE)
        self.expect(mapping.get_by_label('Project ID')).to_have_value(PROJECT)
        self.expect(mapping.get_by_label('默认仓库')).to_have_value('qa/first')
        self.assertEqual(self.config()['connections']['qa']['defaults'],
                         {WORKSPACE: {'repository': 'qa/first', 'project_id': PROJECT}})

        def read_issue(command, env):
            self.assertEqual(command[command.index('--workspace-id') + 1], WORKSPACE)
            if command[-6:] == ['project', 'resource', 'list', PROJECT, '--output', 'json']:
                return {'resources': []}
            self.assertEqual(command[-5:], ['issue', 'get', 'QA-42', '--output', 'json'])
            return {'id': ISSUE, 'identifier': 'QA-42', 'status': 'todo', 'project_id': PROJECT,
                    'workspace_id': WORKSPACE}

        with patch.object(multica_integration, '_read_json_once', side_effect=read_issue) as transport:
            selection = development_entry.development_selection(self.root, issue_url='QA-42')
        self.assertEqual(transport.call_count, 2)  # Issue and project resources, never a real CLI.
        workflow, slug, (path, _), binding = selection
        self.assertEqual((workflow, slug, path, binding['issue_id']), ('custom-development', 'qa/first', first, ISSUE))

        article = self.page.get_by_role('article', name='仓库 qa/first')
        self.expect(article.get_by_label('允许此仓库请求合并')).to_be_checked()
        article.get_by_label('允许此仓库请求合并').uncheck()
        article.get_by_label('默认 Workflow ID').fill('')
        self.submit(article, '保存仓库', '已保存仓库注册表。')
        self.assertFalse(workspace.repository_merge_allowed(self.root, 'qa/first'))
        self.assertIsNone(workspace.repository_registry(self.root)['qa/first'][2])
        self.submit(mapping, '移除默认映射')
        self.assertNotIn('defaults', self.config()['connections']['qa'])
        self.submit(article, '删除仓库登记', '已保存仓库注册表。')
        self.expect(article).to_have_count(0)
        self.assertEqual(set(workspace.repository_registry(self.root)), {'qa/second'})
        self.assertTrue(first.is_dir())
        self.assertFalse((self.base / 'Run trees').exists())
        self.assertFalse((self.other / workspace.REPOSITORIES).exists())
        self.assertFalse((self.other / multica_integration.CONFIG).exists())
        self.assertEqual(self.calls, [('workspace', 'list')])
        self.assertLessEqual(self.page.locator('html').evaluate('(el) => el.scrollWidth'), 390)
        self.assert_clean()

    def test_discover_allowed_workspace_and_agent_then_save_and_remove_role(self):
        self.seed()
        self.page.set_viewport_size({'width': 1280, 'height': 900})
        self.open(ROUTE)
        article = self.page.get_by_role('article', name='连接 qa')
        self.submit(article, '查询 Workspace', '已查询 Workspace。')
        workspaces = article.locator('select[name="workspace"]')
        self.expect(workspaces.locator('option')).to_have_count(2)
        workspaces.select_option(WORKSPACE)
        self.submit(article, '查询 Agent', '已查询 Agent。')
        self.expect(article.get_by_text('在线状态：在线 · Agent 状态：idle · 平台：macos', exact=False)).to_be_visible()
        self.expect(article.get_by_text('在线状态：未知 · Agent 状态：未知 · 平台：未知', exact=False)).to_be_visible()
        self.assertNotIn(OPAQUE_DEVICE, self.page.content())
        self.expect(article.locator('qa')).to_have_count(0)
        agents = article.locator('select[name="agent"]')
        self.expect(agents.locator('option')).to_have_count(3)
        agents.select_option(UNKNOWN_AGENT)
        article.locator('select[name="platform"]').select_option('windows')
        role = article.get_by_label('角色名称')
        role.fill('review_er')
        self.assertTrue(role.evaluate('(input) => input.validity.patternMismatch'))
        role.fill('reviewer')
        self.submit(article, '保存角色绑定')
        self.open(ROUTE)
        self.expect(article.get_by_text('reviewer', exact=True)).to_be_visible()
        self.expect(article.get_by_text(UNKNOWN_AGENT, exact=True)).to_be_visible()
        self.assertEqual(self.config()['connections']['qa']['roles'][WORKSPACE]['reviewer'],
                         {'agent_id': UNKNOWN_AGENT, 'platform': 'windows', 'label': 'Unknown platform'})
        self.submit(article, '移除角色绑定')
        self.expect(article.get_by_text('尚未绑定角色。')).to_be_visible()
        self.assertEqual(self.config()['connections']['qa']['roles'], {})
        self.assertEqual(self.calls, [('workspace', 'list')]
                         + [('workspace', 'list'), ('agent', 'list'), ('runtime', 'list')] * 2)
        self.assert_clean()
