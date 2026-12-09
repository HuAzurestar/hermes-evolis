"""Chromium coverage for the revision-bound Workflow editor."""

import json
import os
from unittest import TestCase, skipUnless
from unittest.mock import patch

import test_dashboard_api_runtime as runtime
from evolis.surfaces.dashboard import dashboard_react


class WorkflowOverrideBrowserTests(TestCase):
    @skipUnless(os.environ.get('EVOLIS_TEST_BROWSER') == '1', 'set EVOLIS_TEST_BROWSER=1')
    def test_operator_workflow_override_edit_and_reopen(self):
        from playwright.sync_api import expect, sync_playwright

        fixture = runtime.CombinedDashboardTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        site = fixture.browser_site(fixture.root / 'profiles' / 'evolis', True)
        with (patch.object(dashboard_react, 'BUNDLE_ROOT', runtime.fixtures.PACKAGED_BUNDLE),
              sync_playwright() as playwright, playwright.chromium.launch() as browser):
            page = browser.new_page(viewport={'width': 1280, 'height': 800})
            page.set_default_timeout(5000)
            page.context.add_cookies([{'name': 'operator', 'value': 'fixture', 'url': site}])
            page.goto(site + '/p/default/system')
            row = page.get_by_role('row').filter(has_text='evolis-development').first
            editor = row.get_by_role('button', name='Edit Workflow configuration')
            editor.click()
            override = row.get_by_role('textbox', name='Workflow override JSON')
            override.fill(json.dumps({'schema': 'evolis.workflow-config/v1', 'require_remote_preview': False}))
            row.get_by_role('button', name='Save Workflow configuration').click()
            expect(row.get_by_text('Saved and read back from the Profile.')).to_be_visible()
            row.get_by_role('button', name='Close editor').click()
            editor.click()
            expect(override).to_be_visible()
            self.assertIs(json.loads(override.input_value())['require_remote_preview'], False)
