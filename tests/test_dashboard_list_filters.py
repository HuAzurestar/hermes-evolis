import os
from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import urlopen

from evolis.dashboard_runs import matching_runs, order_runs
from evolis.session_binding import Caller, SessionBinding
from evolis.run_store import _publish
from evolis.workflow import CapabilityRegistry
from test_dashboard_runs import serving


class Links(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.result = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            self.result.append(dict(attrs)['href'])


def run_ids(html, base):
    return [urlsplit(href).path.removeprefix(base + '/') for href in Links(html).result
            if urlsplit(href).path.startswith(base + '/') and len(urlsplit(href).path.removeprefix(base + '/')) == 32]


class ListFilterTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / 'task').mkdir()
        (self.root / 'workflow').mkdir()
        (self.root / 'task/card.yaml').write_text('title: Check\nguide: Inspect\ntools: []\nacceptance: []\n')
        for workflow in ('alpha', 'alpha-next'):
            (self.root / f'workflow/{workflow}.yaml').write_text(
                f'schema: evolis.workflow/v1\nid: {workflow}\ntasks: [{{id: A, uses: card, rely: []}}]\n')
        binding = SessionBinding(self.root)
        self.active = self.seed(binding, 'alpha', '2026-01-01', '2026-04-01')
        self.second = self.seed(binding, 'alpha', '2026-02-01', '2026-03-01')
        self.other = self.seed(binding, 'alpha-next', '2026-02-02', '2026-02-02')
        self.completed = self.seed(binding, 'alpha', '2026-05-01', '2026-05-01', completed=True)
        self.paused = self.seed(binding, 'alpha', '2026-06-01', '2026-06-01', paused=True)

    @staticmethod
    def seed(binding, workflow, created, updated, *, completed=False, paused=False):
        actor = Caller('session-' + created, 'route-' + created)
        run_id = binding.run(actor, {'workflow_name': workflow}, CapabilityRegistry({}, {}))['run_id']
        store = binding.store
        snapshot = store.read(run_id)
        snapshot['summary'] = 'Sample & <ready>'
        snapshot['created_at'] = created + 'T00:00:00Z'
        snapshot['updated_at'] = updated + 'T00:00:00Z'
        if completed:
            snapshot['task_states']['A'] = 'S'
        if paused:
            snapshot['control']['execution_allowed'] = False
        _publish(store._path(run_id), snapshot)
        return run_id

    @staticmethod
    def get(url, path):
        with urlopen(url + path, timeout=5) as response:
            return response.read().decode()

    def test_status_categories_and_total_sort_order(self):
        states = ['active', 'completed', 'paused', 'logged_out', 'session_ended', 'cancelled', 'failed',
                  'reconnect_required']
        runs = [{'run_id': state, 'control_state': state, 'workflow_id': 'alpha', 'state': 'P'} for state in states]
        for option, expected in [('all', states), ('active', ['active']), ('completed', ['completed']),
                                 ('inactive', states[2:7])]:
            with self.subTest(option=option):
                self.assertEqual([run['run_id'] for run in matching_runs(runs, {'status': option})], expected)
        items = [{'run_id': 'z', 'created_at': 'bad', 'updated_at': 'bad'},
                 {'run_id': 'b', 'created_at': '2026-01-01T04:00:00+04:00', 'updated_at': '2026-02-01T00:00:00Z'},
                 {'run_id': 'a', 'created_at': '2026-01-01T00:00:00Z', 'updated_at': '2026-01-01T00:00:00Z'}]
        self.assertEqual([run['run_id'] for run in order_runs(items, 'created_desc')], ['a', 'b', 'z'])
        self.assertEqual([run['run_id'] for run in order_runs(items, 'updated_desc')], ['b', 'a', 'z'])

    def test_scoped_results_sidebar_and_detail_use_one_query(self):
        base = '/p/default/runs'
        params = {'q': 'Sample & <ready>', 'state': 'P', 'activity': 'active', 'status': 'active',
                  'workflow': 'alpha', 'sort': 'created_desc'}
        query = urlencode(params)
        with serving(data_root=self.root, initial_profile='default') as url:
            default = self.get(url, base)
            self.assertEqual(run_ids(default.split('</main>', 1)[1], base),
                             [self.other, self.second, self.active, self.paused, self.completed])
            html = self.get(url, base + '?' + query)
            self.assertEqual(run_ids(html.split('<article class="run-row">', 1)[1].split('</main>', 1)[0], base),
                             [self.second, self.active])
            self.assertEqual(run_ids(html.split('</main>', 1)[1], base), [self.second, self.active])
            self.assertEqual(run_ids(html.split('</details>', 1)[1].split('<header', 1)[0], base),
                             [self.second, self.active])
            self.assertIn('value="Sample &amp; &lt;ready&gt;"', html)
            self.assertIn('<option value="created_desc" selected>', html)
            self.assertIn('<option value="alpha-next">', html)
            detail_link = next(href for href in Links(html).result if urlsplit(href).path == f'{base}/{self.active}')
            self.assertEqual(parse_qs(urlsplit(detail_link).query), {key: [val] for key, val in params.items()})
            detail = self.get(url, detail_link + '&unrelated=do-not-carry')
            self.assertIn(base + '?' + query, Links(detail).result)
            self.assertIn(f'{base}/{self.active}/tasks/A?' + query, Links(detail).result)
            self.assertEqual(run_ids(detail.split('</main>', 1)[1], base), [self.second, self.active])
            homepage = self.get(url, '/p/default/platform-preview?' + query)
            self.assertEqual(run_ids(homepage.split('</main>', 1)[1], base), [self.second, self.active])
            empty = self.get(url, base + '?status=completed&workflow=alpha-next')
            self.assertIn('No matching Runs.', empty)
            self.assertFalse(run_ids(empty, base))

    def test_http_update_sort_uses_committed_update_times_not_creation(self):
        with serving(self.root) as url:
            html = self.get(url, '/runs?status=active&workflow=alpha&sort=updated_desc')
            self.assertEqual(run_ids(html, '/runs'), [self.active, self.second])

    def test_legacy_search_and_unscoped_sort(self):
        with serving(self.root) as url:
            self.assertEqual(run_ids(self.get(url, '/runs?sort=created_desc'), '/runs'),
                             [self.paused, self.completed, self.other, self.second, self.active])
            self.assertEqual(run_ids(self.get(url, '/runs?activity=active&state=P'), '/runs'),
                             [self.other, self.second, self.active])
            self.assertEqual(run_ids(self.get(url, '/runs?status=completed'), '/runs'), [self.completed])
            self.assertEqual(run_ids(self.get(url, '/runs?status=inactive'), '/runs'), [self.paused])
            self.assertEqual(run_ids(self.get(url, '/runs?q=' + self.active), '/runs'), [self.active])

    @unittest.skipUnless(os.environ.get('EVOLIS_TEST_BROWSER') == '1', 'set EVOLIS_TEST_BROWSER=1 for browser tests')
    def test_browser_filter_form_desktop_sidebar_mobile_drawer_and_back(self):
        from playwright.sync_api import sync_playwright

        with serving(data_root=self.root, initial_profile='default') as url, sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            for width in (1280, 390):
                with self.subTest(width=width):
                    page = browser.new_page(viewport={'width': width, 'height': 800})
                    page.goto(url + '/')
                    form = page.locator('form.controls')
                    form.get_by_label('Status').select_option('active')
                    form.get_by_label('Workflow', exact=True).select_option('alpha')
                    form.get_by_label('Sort').select_option('created_desc')
                    form.get_by_role('button', name='Find Runs').click()
                    if width == 390:
                        items = page.locator('.drawer-items')
                        items.locator('summary').click()
                    else:
                        items = page.locator('aside.items')
                    self.assertEqual(run_ids(items.inner_html(), '/p/default/runs'), [self.second, self.active])
                    items.get_by_role('link').first.click()
                    page.locator('.run-summary').get_by_role('link', name='A', exact=True).click()
                    self.assertEqual(urlsplit(page.url).path, f'/p/default/runs/{self.second}/tasks/A')
                    page.get_by_role('link', name='Back to Runs').click()
                    self.assertEqual(urlsplit(page.url).path, '/p/default/runs')
                    self.assertEqual(page.get_by_label('Status').input_value(), 'active')
                    self.assertEqual(page.get_by_label('Workflow', exact=True).input_value(), 'alpha')
                    self.assertEqual(page.get_by_label('Sort').input_value(), 'created_desc')
                    page.close()
            browser.close()
