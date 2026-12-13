"""Run with the CI Playwright Python: PYTHONPATH=tests python web/test_workbench_browser.py."""
import os
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPConnection
from pathlib import Path
from time import time
from unittest import TestCase, main
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright  # pyright: ignore[reportMissingImports]

from evolis.storage.blob_store import ProfileBlobStore
from evolis.surfaces.dashboard import dashboard_react
import test_dashboard_api_runtime as runtime  # pyright: ignore[reportMissingImports]
from test_pola240_disclosure import _attach  # pyright: ignore[reportMissingImports]


def bundle_root():
    path = os.environ.get('EVOLIS_TEST_DASHBOARD_BUNDLE')
    return Path(path).resolve() if path else runtime.fixtures.PACKAGED_BUNDLE


class DisclosureProxy(runtime.OperatorProxy):
    """Forward the explicit L3 action in addition to the standard fixture headers."""

    def forward(self):
        if '/content?' not in self.path or '/blobs/' not in self.path:
            return super().forward()
        if not self.path.startswith(runtime.MOUNT + '/') or self.headers.get('Cookie') != 'operator=fixture':
            self.send_error(403)
            return None
        allowed = {'origin', 'sec-fetch-site', 'x-evolis-blob-action'}
        headers = {name: value for name, value in self.headers.items() if name.lower() in allowed}
        headers['X-Evolis-Operator-Proxy'] = runtime.PROXY_TOKEN
        with closing(HTTPConnection('127.0.0.1', self.upstream.server_port, timeout=10)) as conn:
            conn.request('GET', self.path.removeprefix(runtime.MOUNT), headers=headers)
            with conn.getresponse() as reply:
                self.send_response(reply.status)
                for name, value in reply.getheaders():
                    if name.lower() not in ('connection', 'transfer-encoding'):
                        self.send_header(name, value)
                self.end_headers()
                while chunk := reply.read1(8192):
                    self.wfile.write(chunk)
        return None


class WorkbenchBrowserTests(TestCase):
    def test_open_approval_controls_expire_without_an_answer(self):
        fixture = runtime.CombinedDashboardTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        recovery = runtime.recovery_fixtures.RecoveryTests()
        self.addCleanup(recovery.doCleanups)
        issued_at = int(time())
        case, _, offer, _, waiting = recovery.protected_wait(issued_at=issued_at)
        bundle = patch.object(dashboard_react, 'BUNDLE_ROOT', bundle_root())
        bundle.start()
        fixture.addCleanup(bundle.stop)
        site = fixture.browser_site(case.binding.profile_root, True)
        deadline = offer['authorization']['expires']
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                for route in (f'runs/{case.run_id}', f'approvals?run={case.run_id}', f'runs?selected={case.run_id}'):
                    with self.subTest(route=route):
                        page = browser.new_page()
                        page.set_default_timeout(3500)
                        page.context.add_cookies([{'name': 'operator', 'value': 'fixture', 'url': site + '/'}])
                        page.clock.install(time=datetime.fromtimestamp(deadline - 15, timezone.utc))
                        posts = []
                        page.on('request', lambda req: posts.append(req.url) if req.method == 'POST' else None)
                        response = page.goto(f'{site}/p/default/{route}')
                        self.assertEqual(response.status if response else None, 200)
                        if route.startswith('runs?'):
                            pane = page.locator('.run-pane')
                            expect(pane).to_have_attribute('data-run', case.run_id)
                            pane.get_by_text('Actions & input', exact=True).click()
                        approve = page.get_by_role('button', name='Approve', exact=True)
                        expect(approve).to_be_enabled()
                        if route.startswith('runs/'):
                            detail = page.get_by_role('complementary', name='Run details')
                            expect(detail.get_by_text('Approval required', exact=True)).to_be_visible()
                        page.clock.fast_forward('00:00:16')
                        expect(page.get_by_text('Approval offer expired.', exact=False)).to_be_visible()
                        if route.startswith('runs/'):
                            expect(detail.get_by_text('Approval expired', exact=True)).to_be_visible()
                            expect(detail.get_by_text('Approval required', exact=True)).to_have_count(0)
                        expect(approve).to_have_count(0)
                        self.assertFalse(posts)
                        self.assertEqual(case.read()['revision'], waiting['revision'])
                        page.close()
            finally:
                browser.close()

    def test_three_viewports_and_explicit_disclosure(self):
        fixture = runtime.CombinedDashboardTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        bundle = patch.object(dashboard_react, 'BUNDLE_ROOT', bundle_root())
        bundle.start()
        fixture.addCleanup(bundle.stop)
        profile = fixture.root / 'profiles' / 'evolis'
        payload = b'0123456789' * 120_000
        digest = _attach(profile, fixture.run_id, payload)
        preview = profile / 'evolis' / 'blob-previews' / digest[:2] / digest
        preview.parent.mkdir(parents=True)
        preview.write_text('Registered bounded preview', encoding='utf-8')
        with patch.object(runtime, "OperatorProxy", DisclosureProxy):
            site = fixture.browser_site(fixture.root, True)
        screenshot_dir = os.environ.get('EVOLIS_TEST_SCREENSHOTS')
        if screenshot_dir:
            Path(screenshot_dir).mkdir(parents=True, exist_ok=True)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                for width, height in ((1440, 900), (1280, 800), (390, 844)):
                    with self.subTest(viewport=(width, height)):
                        page = browser.new_page(viewport={'width': width, 'height': height})
                        page.set_default_timeout(6500)
                        page.context.add_cookies([{'name': 'operator', 'value': 'fixture', 'url': site + '/'}])
                        calls = []
                        page.on('request', lambda request, history=calls: history.append(request.url))
                        for name, route, heading in (
                            ('runs', 'runs', 'Runs'), ('approvals', 'approvals', 'Approvals'),
                            ('workflows-projects', 'next/projects', 'Workflows & Projects'),
                            ('insights', 'insights', 'Insights'), ('system', 'system', 'System'),
                        ):
                            page.goto(f'{site}/p/evolis/{route}')
                            expect(page.get_by_role('heading', name=heading, exact=True)).to_be_visible()
                            expect(page.locator('details, summary')).to_have_count(0)
                            expect(page.locator('.workbench')).to_have_count(1)
                            self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))
                            if name == 'insights':
                                expect(page.get_by_text('Daily rollups unavailable.', exact=True)).to_have_count(0)
                                expect(page.get_by_role('table', name='Indexed window totals')).to_be_visible()
                                with page.expect_response(lambda response: 'window=30d' in response.url) as daily:
                                    page.get_by_label('UTC window').select_option('30d')
                                self.assertEqual(daily.value.status, 200)
                            if name == 'system':
                                expect(page.get_by_role('heading', name='Host runtimes', exact=True)).to_be_visible()
                                with page.expect_response('**/api/v1/profiles/evolis/extensions') as inventory:
                                    page.get_by_role('button', name='Inspect extension catalog').click()
                                self.assertEqual(inventory.value.status, 200)
                                expect(page.get_by_role('heading', name='MCP servers')).to_be_visible()
                            if screenshot_dir:
                                page.screenshot(path=str(Path(screenshot_dir) / f'{name}-{width}x{height}.png'),
                                                animations='disabled', scale='css')
                        with patch.object(ProfileBlobStore, 'open_original', side_effect=AssertionError('unexpected L3')):
                            page.goto(f'{site}/p/evolis/runs/{fixture.run_id}')
                            expect(page.get_by_role('heading', name='Registered evidence')).to_be_visible()
                            self.assertFalse(any('/blobs/' in url or '/trajectory/tree' in url for url in calls))
                            with page.expect_response(f'**/blobs/{digest}/preview') as bounded:
                                page.get_by_role('button', name='Preview evidence').click()
                            self.assertEqual(bounded.value.status, 200)
                            expect(page.get_by_text('Registered bounded preview', exact=True)).to_be_visible()
                            self.assertFalse(any('/content?' in url for url in calls))
                            with page.expect_response('**/milestones?stage=claim') as milestone:
                                page.get_by_label('Checkout stage').select_option('claim')
                            self.assertEqual(milestone.value.json()['stage'], 'claim')
                        if width == 1440:
                            with (page.expect_download() as downloaded,
                                  page.expect_response(lambda response: '/content?' in response.url) as opened):
                                page.get_by_role('button', name='Download 0–1,048,575 (byte range)', exact=True).click()
                            self.assertEqual(opened.value.status, 206)
                            self.assertEqual(downloaded.value.path().read_bytes(), payload[:1024 * 1024])
                        self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))
                        page.close()
            finally:
                browser.close()


if __name__ == '__main__':
    main(verbosity=2)