"""Saved integration settings on a disposable Dashboard Profile."""
import json
import os
from contextlib import closing
from http.client import HTTPConnection
from unittest import TestCase, skipUnless
from unittest.mock import patch
from urllib.parse import urlsplit

import test_dashboard_api_runtime as runtime
from evolis.connectors.multica.multica_integration import CONFIG, load_config
from evolis.surfaces.dashboard import dashboard_react


class IntegrationSettingsTests(TestCase):
    def setUp(self):
        self.fixture = runtime.CombinedDashboardTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.profile = self.fixture.root / 'profiles' / 'evolis'
        self.site = self.fixture.browser_site(self.profile, True)
        self.path = '/api/v1/profiles/default/integrations/configuration'
        self.headers = {'Origin': self.site.removesuffix(runtime.MOUNT), 'Cookie': 'operator=fixture',
                        'X-Evolis-CSRF': self.fixture.server.run_action_token}

    def read_settings(self):
        target = urlsplit(self.site + self.path)
        with closing(HTTPConnection(target.netloc, timeout=5)) as connection:
            connection.request('GET', target.path, headers={'Cookie': 'operator=fixture'})
            with connection.getresponse() as reply:
                self.assertEqual(reply.status, 200)
                return json.loads(reply.read())

    def test_validated_settings_are_guarded_and_read_back(self):
        self.assertEqual(self.fixture.get(self.path)[0], 403)
        before = self.read_settings()

        def post(payload, headers):
            return runtime.post_json(self.site + self.path, payload, headers)

        payload = {**before, 'settings_json': json.dumps(dict(enabled=True, default_connection=None, connections={}))}
        for name, value in [('Origin', 'https://wrong.example'), ('X-Evolis-CSRF', '')]:
            self.assertEqual(post(payload, self.headers | {name: value})[0], 403)
        self.assertEqual(post({**before, 'settings_json': '{"enabled":false,"enabled":true}'}, self.headers)[0], 400)
        self.assertFalse((self.profile / CONFIG).exists())
        status, saved = post(payload, self.headers)
        self.assertEqual(status, 200)
        self.assertTrue(load_config(self.profile)['enabled'])
        self.assertEqual(self.read_settings(), saved)
        self.assertNotEqual(saved['revision'], before['revision'])
        self.assertNotIn('_connection_ids', saved['settings_json'])
        self.assertEqual(post(payload, self.headers)[0], 409)
        self.assertEqual(self.read_settings(), saved)

    @skipUnless(os.environ.get('EVOLIS_TEST_BROWSER') == '1', 'set EVOLIS_TEST_BROWSER=1')
    def test_operator_can_confirm_save_and_reopen_settings(self):
        from playwright.sync_api import expect, sync_playwright

        with (patch.object(dashboard_react, 'BUNDLE_ROOT', runtime.fixtures.PACKAGED_BUNDLE),
              sync_playwright() as playwright, playwright.chromium.launch() as browser):
            page = browser.new_page(viewport={'width': 1440, 'height': 900})
            page.set_default_timeout(5000)
            page.goto(self.fixture.server.url + '/p/default/system')
            expect(page.get_by_role('region', name='Integrations')).to_contain_text('Multica: Disabled')
            expect(page.get_by_role('button', name='Edit Multica settings')).to_have_count(0)
            page.context.add_cookies([{'name': 'operator', 'value': 'fixture', 'url': self.site}])
            page.goto(self.site + '/p/default/system')
            edit = page.get_by_role('button', name='Edit Multica settings')
            edit.click()
            editor = page.get_by_role('textbox', name='Multica settings JSON')
            editor.fill(json.dumps(dict(enabled=True, default_connection=None, connections={})))
            review = page.get_by_role('button', name='Review Multica settings')
            review.click()
            page.get_by_role('button', name='Keep editing').click()
            self.assertFalse((self.profile / CONFIG).exists())
            review.click()
            page.get_by_role('button', name='Confirm Multica settings').click()
            expect(page.get_by_text('Multica settings saved and read back.')).to_be_visible()
            expect(page.get_by_role('region', name='Integrations')).to_contain_text('Multica: Enabled')
            page.get_by_role('button', name='Close settings editor').click()
            edit.click()
            expect(editor).to_be_visible()
            self.assertTrue(json.loads(editor.input_value())['enabled'])
