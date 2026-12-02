import contextlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from evolis.asset_install import AssetManager
from evolis.dashboard import DashboardServer, _remote_read_route
from evolis.profile import OWNER, OWNER_FILE
from evolis.workflow_config import SCHEMA


class DashboardAssetTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(TemporaryDirectory())).resolve()
        self.home = self.root / 'profiles' / 'work'
        self.home.mkdir(parents=True)
        (self.home / 'config.yaml').write_text('{}\n')
        (self.home / OWNER_FILE).write_bytes(OWNER)
        self.server = stack.enter_context(DashboardServer(0, data_root=self.root, initial_profile='work',
                                                          running_version='2.0'))
        thread = Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        thread.start()
        stack.callback(thread.join, 5)
        stack.callback(self.server.shutdown)
        self.manager = AssetManager(self.home, package_version='1.0')
        self.workflow = 'generic-pr-development'
        self.definition = self.home / 'workflow' / (self.workflow + '.yaml')
        self.config = self.home / 'evolis' / 'workflow-configs' / (self.workflow + '.json')
        self.url = '/p/work/platform-preview/workflows/' + self.workflow
        self.update = '/p/work/asset-update'

    def request(self, path, fields=None, **headers):
        conn = HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
        try:
            if fields is not None:
                headers.setdefault('Origin', self.server.url)
                headers.setdefault('Content-Type', 'application/x-www-form-urlencoded')
            conn.request('GET' if fields is None else 'POST', path,
                         None if fields is None else urlencode(fields), headers)
            response = conn.getresponse()
            return response.status, response.read().decode(), response.getheader('Location')
        finally:
            conn.close()

    def form(self, page, action):
        for fragment in re.findall(r'<form\b.*?</form>', page, flags=re.S):
            fields = dict(re.findall(r'<input type="hidden" name="([^\"]+)" value="([^\"]*)">', fragment))
            if fields.get('action') == action:
                return fields
        self.fail(f'Expected a {action!r} form')

    def save_form(self, payload):
        code, page, _ = self.request(self.url)
        self.assertEqual(code, 200)
        return {**self.form(page, 'save'), 'payload': json.dumps(payload)}

    def test_configuration_is_separate_and_guarded(self):
        self.manager.mutate('add', self.workflow)
        before = self.definition.read_bytes(), self.manager.manifest.read_bytes()
        secret = 'UNSAFE_FORM_VALUE'
        fields = self.save_form({'schema': SCHEMA, 'api_key': secret})
        code, page, _ = self.request(self.url + '/configuration', fields)
        self.assertEqual(code, 400)
        self.assertNotIn(secret, page)
        self.assertFalse(self.config.exists())
        fields = self.save_form({'schema': SCHEMA, 'landing_mode': 'direct', 'merge_method': 'squash',
                                 'auto_ready_on_approve': False, 'require_remote_preview': True})
        self.assertEqual(self.request(self.url + '/configuration', fields, Origin='https://wrong.test')[0], 403)
        self.assertEqual(self.request(self.url + '/configuration', {**fields, 'token': ''})[0], 403)
        self.assertEqual(self.request(self.url.replace('/p/work', '') + '/configuration', fields)[0], 404)
        self.assertEqual(self.request(self.url + '/configuration', fields), (303, '', self.url))
        self.assertEqual(self.request(self.url + '/configuration', fields)[0], 409)
        self.assertEqual(json.loads(self.config.read_bytes())['landing_mode'], 'direct')
        self.assertEqual((self.definition.read_bytes(), self.manager.manifest.read_bytes()), before)
        body = self.request(self.url)[1]
        for label in ('只读 Workflow 模板', 'Workflow 覆写 JSON', '配置来源', 'workflow-configs',
                      'bundled-development-self-test', 'direct'):
            self.assertIn(label, body)
        # An unsafe hand-written config must not be printed back to the browser.
        self.config.write_text(json.dumps({'schema': SCHEMA, 'auth_token': secret}))
        self.assertNotIn(secret, self.request(self.url)[1])

    def test_install_upgrade_and_profile_sync_preserve_operator_data(self):
        self.assertIn('未安装', self.request(self.url)[1])
        preview_url = self.update + '?workflow=' + self.workflow
        self.assertEqual(self.request(preview_url)[0], 200)
        self.assertFalse(self.definition.exists())
        fields = self.form(self.request(preview_url)[1], 'apply')
        self.assertEqual(self.request(self.update, fields, Origin='https://different.example')[0], 403)
        self.assertEqual(self.request(self.update, {**fields, 'token': ''})[0], 403)
        self.assertEqual(self.request(self.update, fields)[0], 200)
        self.assertEqual(self.request(self.update, fields)[0], 409)
        self.assertTrue(self.definition.exists())
        self.assertEqual(self.request(self.url + '/configuration', self.save_form({'schema': SCHEMA}))[0], 303)
        fixtures = [self.config, self.home / 'evolis/runs/run.json', self.home / 'evolis/evidence/report.json']
        for file in fixtures[1:]:
            file.parent.mkdir(parents=True)
            file.write_bytes(b'untouched')
        originals = [file.read_bytes() for file in fixtures]
        self.manager.mutate('add', 'verify-only')
        page = self.request('/p/work/updates')[1]
        for label in ('Profile 插件与内置资产', '可更新', '1.0', '2.0', '未安装'):
            self.assertIn(label, page)
        fields = self.form(self.request(self.update)[1], 'apply')
        with contextlib.redirect_stdout(None):
            self.assertIn('重启', self.request(self.update, fields)[1])
        receipt = self.home / 'plugins/evolis/.evolis-version.json'
        self.assertEqual(json.loads(receipt.read_bytes())['version'], '2.0')
        self.assertEqual(json.loads(self.manager.manifest.read_bytes())['workflow']['verify-only']['version'], '2.0')
        self.assertEqual([file.read_bytes() for file in fixtures], originals)
        self.assertNotIn('确认安装或更新', self.request(self.update)[1])

    def test_conflict_and_profile_binding_do_not_write(self):
        self.manager.mutate('add', self.workflow)
        fields = self.form(self.request(self.update + '?workflow=' + self.workflow)[1], 'apply')
        other = self.home.with_name('other')
        other.mkdir()
        (other / 'config.yaml').write_text('{}\n')
        (other / OWNER_FILE).write_bytes(OWNER)
        AssetManager(other, package_version='1.0').mutate('add', self.workflow)
        self.assertEqual(self.request('/p/other/asset-update', fields)[0], 409)
        self.definition.write_bytes(self.definition.read_bytes() + b'# local drift\n')
        original = self.manager.manifest.read_bytes()
        self.assertEqual(self.request(self.update, fields)[0], 409)
        self.assertTrue(self.definition.read_bytes().endswith(b'# local drift\n'))
        self.assertEqual(self.manager.manifest.read_bytes(), original)
        self.assertFalse((self.home / 'plugins/evolis').exists())
        self.assertEqual(self.request(self.update)[0], 409)
        self.assertFalse(_remote_read_route(self.update))
        self.assertFalse(_remote_read_route(self.url + '/configuration'))

    def test_probe_is_guarded_and_never_exposes_error_details(self):
        page = self.request(self.url)[1]
        probe = self.form(page, 'probe')
        with patch('evolis.dashboard_assets._probe', side_effect=ValueError('PRIVATE_ENDPOINT')) as check:
            self.assertEqual(self.request(self.url + '/configuration', probe, Origin='https://wrong.test')[0], 403)
            check.assert_not_called()
            status, page, _ = self.request(self.url + '/configuration', probe)
            self.assertEqual(status, 502)
            self.assertNotIn('PRIVATE_ENDPOINT', page)
            check.assert_called_once_with(self.home, self.workflow)
        self.assertFalse(self.config.exists())

    @unittest.skipUnless(os.environ.get('EVOLIS_TEST_BROWSER') == '1', 'Playwright opt-in')
    def test_browser_installs_and_saves_from_workflow_page(self):
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                page = browser.new_page(viewport={'width': 390, 'height': 850})
                page.goto(self.server.url + self.url)
                page.get_by_role('link', name='预览安装 Workflow').click()
                page.get_by_role('button', name='确认安装或更新').click()
                page.get_by_role('link', name='返回', exact=True).click()
                page.get_by_role('textbox', name='Workflow 覆写 JSON').fill(json.dumps({'schema': SCHEMA, 'landing_mode': 'manual'}))
                page.get_by_role('button', name='保存 Workflow 配置').click()
                self.assertTrue(page.url.endswith(self.url))
                self.assertIn('manual', page.get_by_role('textbox', name='Workflow 覆写 JSON').input_value())
                self.assertTrue(self.definition.exists())
                self.assertTrue(self.config.exists())
            finally:
                browser.close()
