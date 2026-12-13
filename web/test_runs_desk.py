"""Exercise the Runs desk against a disposable real Dashboard (no production data)."""
import json
import os
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from test_run_navigation import _seed_workset
from test_workbench_browser import bundle_root, runtime

from evolis.core.session_binding import Caller
from evolis.core.workflow import CapabilityRegistry
from evolis.surfaces.dashboard import dashboard_react


def seed(profile):
    binding, targets = _seed_workset(profile)
    (profile / 'workflow' / 'audit.yaml').write_text(
        'schema: evolis.workflow/v1\nid: audit\ntasks:\n'
        '  - {id: Inspect, uses: card, rely: []}\n  - {id: Report, uses: card, rely: [Inspect]}\n')
    other = binding.run(Caller('unlinked-audit', 'audit-route'),
                        {'workflow_name': 'audit', 'summary': 'Review changes'}, CapabilityRegistry({}, {}))
    return targets, other['run_id']


def observe(page, events):
    def collect(request):
        path = urlsplit(request.url).path
        if '/api/v1/' in path and '/runs' in path:
            events.append([request.method, path.split('/runs', 1)[1] or 'list'])
    page.on('request', collect)


class RunsDeskTests(TestCase):
    def test_switching_filters_disclosure_and_notes(self):
        fixture = runtime.CombinedDashboardTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        targets, other = seed(fixture.root / 'profiles' / 'evolis')
        urls = []
        screenshots = os.environ.get('RUNS_OUTPUT')
        with patch.object(dashboard_react, 'BUNDLE_ROOT', bundle_root()), sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                page = browser.new_page(viewport={'width': 1600, 'height': 1000}, color_scheme='dark')
                observe(page, urls)
                page.set_default_timeout(6000)
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.goto(fixture.server.url + '/p/evolis/runs')
                rows = page.locator('tbody tr')
                pane = page.locator('.run-pane')
                expect(rows).to_have_count(11)
                expect(pane).to_have_attribute('data-ready', 'true')
                expect(pane.locator('ol li').first).to_be_visible()
                self.assertEqual(sum(path.endswith('/summary') for _, path in urls), 1)
                # The live SSE connection may invalidate the index once when opening.
                self.assertIn(sum(path == 'list' for _, path in urls), (1, 2))
                if screenshots:
                    page.screenshot(path=str(Path(screenshots) / 'wide.png'))
                select = page.get_by_label('Filter workflow')
                select.select_option('audit')
                expect(rows).to_have_count(1)
                expect(pane).to_have_attribute('data-run', other)
                expect(pane.locator('.step-strip button')).to_have_count(2)
                expect(pane).not_to_contain_text('Repository')
                select.select_option('')
                search = page.get_by_label('Search Runs')
                search.fill(other)
                expect(rows).to_have_count(1)
                search.fill('no-such-title')
                expect(pane).to_have_count(0)
                search.clear()
                page.get_by_role('button', name='Open only').click()
                expect(rows).to_have_count(10)
                page.locator('[aria-label="Execution status"] button[data-bucket="Blocked"]').click()
                expect(rows).to_have_count(9)
                page.locator('[aria-label="Execution status"]').get_by_text('All', exact=True).click()
                expect(rows).to_have_count(11)
                heading = page.locator('thead th').last
                heading.click()
                expect(heading).to_have_attribute('aria-sort', 'ascending')
                ids = rows.evaluate_all('rs => rs.map(r=>r.dataset.id)')
                self.assertEqual(ids, sorted(ids))
                heading.click()
                self.assertEqual(rows.evaluate_all('rs => rs.map(r=>r.dataset.id)'), ids[::-1])
                rows.first.locator('th a').click()
                page.keyboard.press('ArrowDown')
                expect(pane).to_have_attribute('data-run', ids[-2])
                page.keyboard.press('ArrowUp')
                expect(pane).to_have_attribute('data-run', ids[-1])
                # Select every Run in a single event loop turn, then wait for the actual last summary.
                rows.evaluate_all('rs => rs.forEach(r => r.querySelector("th a").click())')
                expect(pane).to_have_attribute('data-run', ids[0])
                expect(pane).to_have_attribute('data-ready', 'true')
                pending, destination = targets[0]
                # Hold the real response until another Run is ready. AbortSignal may cancel delivery.
                slow = next(key for key in ids[1:] if key not in (pending, other))
                held = []
                pattern = f'**/runs/{slow}/summary'
                page.route(pattern, lambda route: held.append((route, route.fetch())))
                with page.expect_request(pattern):
                    page.locator(f'tr[data-id="{slow}"] th a').click()
                page.locator(f'tr[data-id="{other}"] th a').click()
                expect(pane).to_have_attribute('data-ready', 'true')
                self.assertEqual(len(held), 1)
                route, response = held.pop()
                self.assertEqual(response.status, 200)
                route.fulfill(response=response)
                page.unroute(pattern)
                expect(pane).to_have_attribute('data-run', other)
                expect(pane.locator('.step-strip button')).to_have_count(2)
                expect(pane.locator('a[href*="resume="]')).to_have_count(0)
                page.route(pattern, lambda route: route.abort())
                page.locator(f'tr[data-id="{slow}"] th a').click()
                expect(pane).to_contain_text('Summary unavailable.')
                expect(pane.get_by_text('Actions & input', exact=True)).to_have_count(0)
                page.unroute(pattern)
                page.locator(f'tr[data-id="{pending}"] th a').click()
                expect(pane).to_have_attribute('data-run', pending)
                expect(pane.get_by_role('link', name='View Session history')).to_have_attribute('href', destination)
                pane.locator('.step-strip button').first.click()
                pane.get_by_text('Evidence', exact=True).click()
                self.assertFalse(any('/tasks/' in path or '/blobs/' in path or '/trajectory/' in path or
                                     path.count('/') == 1 for _, path in urls))
                pane.get_by_text('Task details and evidence', exact=False).click()
                expect(pane.get_by_text('Run revision', exact=False)).to_be_visible()
                self.assertTrue(any(path == f'/{pending}/tasks/A' for _, path in urls))
                pane.get_by_text('Raw fields', exact=False).click()
                raw = json.loads(pane.locator('pre').last.inner_text())
                self.assertEqual(raw['run_id'], pending)
                self.assertNotIn('session_id', raw)
                self.assertNotIn('resume', str(raw))
                pane.get_by_text('Workflow notes', exact=False).click()
                pane.get_by_label('Note').fill('Temporary observation')
                pane.get_by_role('button', name='Add', exact=True).click()
                expect(pane).to_contain_text('A · Temporary observation')
                pane.get_by_text('Actions & input', exact=True).click()
                expect(pane).to_contain_text('Select the release scope')
                page.locator(f'tr[data-id="{other}"] th a').click()
                expect(pane).not_to_contain_text('Select the release scope')
                expect(pane.locator('a[href*="resume="]')).to_have_count(0)
                pane.get_by_text('Workflow notes', exact=False).click()
                expect(pane).not_to_contain_text('Temporary observation')
                page.locator(f'tr[data-id="{pending}"] th a').click()
                pane.get_by_text('Workflow notes', exact=False).click()
                expect(pane).to_contain_text('A · Temporary observation')
                page.set_viewport_size({'width': 390, 'height': 844})
                expect(pane).to_have_attribute('data-ready', 'true')
                self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))
                if screenshots:
                    page.evaluate('window.scrollTo(0,0)')
                    page.screenshot(path=str(Path(screenshots) / 'narrow.png'), full_page=True)
                    (Path(screenshots) / 'requests.json').write_text(json.dumps(urls, indent=2))
                pane.get_by_text('Close ×').click()
                expect(pane).to_have_count(0)
                page.get_by_text('Show details').click()
                expect(pane).to_have_attribute('data-run', pending)
                self.assertFalse(errors)
                self.assertTrue(all(method == 'GET' for method, _ in urls))
            finally:
                browser.close()
