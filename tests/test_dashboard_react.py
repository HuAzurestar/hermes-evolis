from http.client import HTTPConnection
import json
from datetime import datetime, timezone
import os
from pathlib import Path
import socket
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from evolis.contracts.dashboard import (HealthInsights, RunDetail, RunPage, SystemPanel,
                                        TrajectoryEventPage, TrajectoryTreePage)
from evolis.core.session_binding import Caller, SessionBinding
from evolis.core.workflow import CapabilityRegistry
from evolis.surfaces.dashboard import dashboard_react
from evolis.surfaces.dashboard.dashboard import DashboardServer, HOST, RemotePreviewServer


PACKAGED_BUNDLE = dashboard_react.BUNDLE_ROOT
SCRIPT = '/dashboard-react/assets/index-Abcd12_-X.js'
STYLE = '/dashboard-react/assets/index-12345678.css'
INDEX = (f'<!doctype html><head><script type="module" src="./assets/{Path(SCRIPT).name}"></script>'
         f'<link rel="stylesheet" href="./assets/{Path(STYLE).name}"></head><div id="root"></div>').encode()
SCRIPT_BYTES = b'export const dashboard = true;\n'
STYLE_BYTES = b'body { margin: 0; }\n'


def build_bundle(root):
    assets = root / 'assets'
    assets.mkdir(parents=True)
    (root / 'index.html').write_bytes(INDEX)
    (assets / Path(SCRIPT).name).write_bytes(SCRIPT_BYTES)
    (assets / Path(STYLE).name).write_bytes(STYLE_BYTES)
    return assets


class UnixConnection(HTTPConnection):
    def __init__(self, socket_path):
        super().__init__('localhost', timeout=3)
        self.socket_path = socket_path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.socket_path)


class DashboardReactTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enter_tempdir()).resolve()
        self.root = self.work / 'data'
        profile = self.root / 'profiles' / 'evolis'
        (profile / 'workflow').mkdir(parents=True)
        (profile / 'task').mkdir()
        (profile / 'config.yaml').write_text('{}\n')
        (profile / 'workflow' / 'demo.yaml').write_text(
            'schema: evolis.workflow/v1\nid: demo\ntasks: [{id: A, uses: card, rely: []}]\n')
        (profile / 'task' / 'card.yaml').write_text(
            'title: Inspect fixture\nguide: Read only\ntools: []\nacceptance: []\n')
        self.run_id = SessionBinding(profile).run(Caller('fixture', 'route'), {'workflow_name': 'demo'},
                                                  CapabilityRegistry({}, {}))['run_id']
        self.bundle = self.work / 'react'
        patcher = patch.object(dashboard_react, 'BUNDLE_ROOT', self.bundle)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Initial selection is deliberately different from the requested Profile.
        self.server = self.start(DashboardServer(0, data_root=self.root))
        self.routes = {
            '': '/platform-preview', '/runs': '/runs', '/runs/' + self.run_id: '/runs/' + self.run_id,
            '/insights': '/trajectory', '/approvals': '/runs', '/system': '/updates', '/train': '/runs',
        }

    def enter_tempdir(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        return temp.name

    def build(self):
        return build_bundle(self.bundle)

    def start(self, server):
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return server

    def request(self, path, *, method='GET', headers=None, server=None):
        server = server or self.server
        connection = (UnixConnection(server.socket_path) if isinstance(server, RemotePreviewServer)
                      else HTTPConnection(HOST, server.server_port, timeout=3))
        try:
            connection.request(method, path, headers=headers or {})
            response = connection.getresponse()
            return response.status, response.headers, response.read()
        finally:
            connection.close()

    def assert_legacy(self, path, canonical):
        status, headers, body = self.request('/p/evolis' + path)
        expected, _, legacy = self.request('/p/evolis' + canonical)
        self.assertEqual(expected, 200)
        self.assertEqual((status, body), (expected, legacy))
        self.assertEqual(headers['Cache-Control'], 'no-store')
        self.assertNotIn('script-src', headers['Content-Security-Policy'])

    def test_missing_bundle_falls_back_on_each_route_and_preserves_query(self):
        for route, canonical in self.routes.items():
            with self.subTest(route=route):
                self.assert_legacy('/next' + route, canonical)
                self.assert_legacy('/legacy' + route, canonical)
        self.assert_legacy('/next/runs?q=demo', '/runs?q=demo')
        self.assertEqual(self.request('/p/evolis/next/runs/' + '0' * 32)[0], 404)
        self.assertEqual(self.request(SCRIPT)[0], 404)
        assets = self.build()
        (assets / Path(STYLE).name).unlink()
        self.assert_legacy('/next/runs', '/runs')
        self.assertEqual(self.request(STYLE)[0], 404)

    def test_present_bundle_is_opt_in_with_explicit_legacy_paths(self):
        self.build()
        for route, canonical in self.routes.items():
            with self.subTest(route=route):
                status, headers, body = self.request('/p/evolis/next' + route)
                self.assertEqual((status, body), (200, dashboard_react.Mount(self.server.url).render(INDEX)))
                self.assertEqual(headers['Content-Type'], 'text/html; charset=utf-8')
                self.assertEqual(headers['Cache-Control'], 'no-store')
                self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
                csp = headers['Content-Security-Policy']
                self.assertIn("script-src 'self'", csp)
                self.assertIn("frame-ancestors 'none'", csp)
                self.assertNotIn('unsafe-inline', csp)
                self.assert_legacy('/legacy' + route, canonical)
        for path in ('/', '/runs', '/p/evolis/runs'):
            status, _, body = self.request(path)
            self.assertEqual(status, 200)
            self.assertNotEqual(body, INDEX)

    def test_only_hashed_bundle_assets_are_served(self):
        assets = self.build()
        (assets / 'plain.js').write_text('not a build asset')
        (assets / 'index-Abcd12_-X.js.map').write_text('not public')
        if os.name == 'posix':
            (assets / 'linked-abcdefgh.js').symlink_to(assets / Path(SCRIPT).name)
        for path, content_type, expected in ((SCRIPT, 'text/javascript', SCRIPT_BYTES),
                                             (STYLE, 'text/css', STYLE_BYTES)):
            status, headers, body = self.request(path)
            self.assertEqual((status, body), (200, expected))
            self.assertEqual(headers['Content-Type'], content_type + '; charset=utf-8')
            self.assertEqual(headers['Cache-Control'], 'public, max-age=31536000, immutable')
            self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
        for path in ('/dashboard-react/index.html', '/dashboard-react/assets/',
                     '/dashboard-react/assets/plain.js', SCRIPT + '.map',
                     '/dashboard-react/assets/linked-abcdefgh.js',
                     '/dashboard-react/assets/missing-abcdefgh.js', '/dashboard-react/assets/../index.html',
                     '/dashboard-react/assets/%2e%2e/index.html', '/' + SCRIPT):
            with self.subTest(path=path):
                status, headers, body = self.request(path)
                self.assertEqual((status, headers['Cache-Control'], body), (404, 'no-store', b''))

    def test_route_and_operator_boundaries(self):
        self.build()
        for path in ('/next', '/p/unknown/next/runs', '/p/unknown/legacy/runs', '/p/evolis/next/',
                     '/p/evolis/next/other', '/p/evolis/legacy/other', '/p/evolis/next/runs/not-a-run',
                     '/p/evolis/next/runs/' + self.run_id + '/cancel', '/p/evolis/next/%72uns',
                     '/p/evolis/next/runs#fragment', '//p/evolis/next/runs'):
            with self.subTest(path=path):
                self.assertEqual(self.request(path)[0], 404)
        for path in ('/p/evolis/next', '/p/evolis/legacy', SCRIPT):
            self.assertEqual(self.request(path, headers={'Host': 'foreign.test'})[0], 403)
            self.assertEqual(self.request(path, method='POST')[0], 404)
        self.assertEqual(self.request('/p/evolis/next', headers={'Origin': 'https://foreign.test'})[0], 403)
        self.assertEqual(self.request('/p/evolis/next', headers={'Sec-Fetch-Site': 'cross-site'})[0], 403)
        self.assertEqual(self.request('/p/evolis/legacy/insights', headers={'Sec-Fetch-Site': 'cross-site'})[0], 403)
        hooks = self.start(DashboardServer(0))
        for path in ('/p/evolis/next', '/p/evolis/legacy', SCRIPT):
            self.assertEqual(self.request(path, server=hooks)[0], 404)

    def test_subpath_mounted_operator_stays_on_legacy(self):
        self.build()
        origin = 'https://operator.example.test'
        token = 'test-operator-token-with-32-bytes'
        with patch.dict(os.environ, EVOLIS_DASHBOARD_ACTION_ORIGIN=origin,
                        EVOLIS_DASHBOARD_OPERATOR_PROXY_TOKEN=token, EVOLIS_DASHBOARD_OPERATOR_BASE_PATH='/operator'):
            proxy = self.start(DashboardServer(0, data_root=self.root))
        headers = {'Origin': origin, 'X-Evolis-Operator-Proxy': token}
        status, _, body = self.request('/p/evolis/next/runs', server=proxy, headers=headers)
        self.assertEqual((status, body),
                         self.request('/p/evolis/runs', server=proxy, headers=headers)[::2])
        self.assertIn(b'href="/operator/p/evolis/runs', body)
        self.assertEqual(self.request('/p/evolis/next', server=proxy)[2], dashboard_react.Mount(proxy.url).render(INDEX))

    @unittest.skipUnless(os.name == 'posix' and hasattr(socket, 'AF_UNIX'), 'requires private Unix sockets')
    def test_authenticated_remote_preview_does_not_serve_modern_or_legacy_aliases(self):
        self.build()
        preview = self.start(RemotePreviewServer(data_root=self.root, public_origin='https://preview.example.test',
                                                 identity='test@example.test', path_prefix='/preview'))
        headers = {'X-Forwarded-Host': 'preview.example.test', 'X-Forwarded-Proto': 'https',
                   'Tailscale-User-Login': 'test@example.test'}
        self.assertEqual(self.request('/p/evolis/runs', headers=headers, server=preview)[0], 200)
        for path in ['/p/evolis/' + mode + route for mode in ('next', 'legacy') for route in self.routes] + [SCRIPT]:
            with self.subTest(path=path):
                self.assertEqual(self.request(path, headers=headers, server=preview)[0], 404)
        self.assertEqual(self.request('/p/evolis/next', server=preview)[0], 403)

    @unittest.skipUnless(os.environ.get('EVOLIS_TEST_BROWSER') == '1', 'set EVOLIS_TEST_BROWSER=1')
    def test_installed_bundle_in_chromium_with_contract_fixtures(self):
        from playwright.sync_api import expect, sync_playwright

        summary = dict(run_id=self.run_id, revision=1, workflow_id='demo', activity='awaiting_human',
                       control_state='paused', state='B', current_task='A', created_at=None, updated_at=None)
        run = dict(summary, task_states={'A': 'B'}, pending_interaction=None, queued_delegation=None,
                   wait_cause='ci_not_triggered')
        stamp = '2026-12-04T00:00:00Z'
        nodes = [dict(node_id=f'node-{i}', parent_id='node-0' if i else None, label=f'Node {i}',
                      narration=None, occurred_at=stamp, task_name='A') for i in range(100)]
        events = [dict(event_id='event-0', kind='step', node_id='node-0', occurred_at=stamp,
                       outcome=None, summary='Redacted fixture event', task_name='A', track='task')]
        detail = f'/runs/{self.run_id}'
        fixtures = {
            '/runs': (RunPage, dict(items=[summary], next_cursor=None)), detail: (RunDetail, run),
            detail + '/trajectory/tree': (TrajectoryTreePage, dict(items=nodes, next_cursor=None)),
            detail + '/trajectory/events': (TrajectoryEventPage, dict(items=events, next_cursor=None)),
            '/insights': (HealthInsights, dict(runs_observed=1, completion_rate=0, friction_free_first_pass_rate=None,
                              friction_density=None, waste_rate=None, silent_false_run_count=0,
                              error_classes=[], friction_codes=[], breakdowns=[], hotspots=[])),
            '/system': (SystemPanel, dict(profile='evolis', version='0.4.0', access_mode='local_operator', health='ok',
                            daemon=None, restart_required=False, ports=[], subprocesses=[], config_errors=[],
                            hook_events_buffered=0)),
        }
        payloads = {path: model.model_validate_json(json.dumps(body)).model_dump(mode='json')
                    for path, (model, body) in fixtures.items()}
        writes = []
        def api(route):
            if route.request.method != 'GET':
                writes.append(route.request.method)
                route.fulfill(status=405, body='')
                return
            path = urlsplit(route.request.url).path.removeprefix('/api/v1/profiles/evolis')
            if path in payloads:
                route.fulfill(json=payloads[path])
            else:
                route.fulfill(status=204, body='')

        self.assertTrue(PACKAGED_BUNDLE.joinpath('index.html').is_file(), 'build before installing the wheel')
        with patch.object(dashboard_react, 'BUNDLE_ROOT', PACKAGED_BUNDLE), sync_playwright() as browser_api:
            browser = browser_api.chromium.launch()
            try:
                page = browser.new_page()
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.route('**/api/v1/**', api)
                root = self.server.url + '/p/evolis/next'
                page.goto(root + '/runs')
                expect(page.locator('.run-pane').get_by_text('Execution permission paused', exact=True)).to_be_visible()
                page.locator(f'.run-pane a[href="/p/evolis/next{detail}"]').click()
                nodes_view = page.get_by_role('region', name='Narrated nodes')
                turn_details = page.get_by_role('button', name='Inspect Turn details', exact=True)
                expect(turn_details).to_have_attribute('aria-expanded', 'false')
                expect(nodes_view).to_have_count(0)
                turn_details.click()
                expect(turn_details).to_have_attribute('aria-expanded', 'true')
                expect(nodes_view.get_by_text('Node 0', exact=True)).to_be_visible()
                self.assertLess(nodes_view.get_by_role('listitem').count(), len(nodes))
                nodes_view.evaluate('(element) => { element.scrollTop = element.scrollHeight; }')
                expect(nodes_view.get_by_text('Node 99', exact=True)).to_be_visible()
                page.get_by_role('button', name='Raw events (redacted)').click()
                expect(page.get_by_text('Redacted fixture event', exact=False)).to_be_visible()
                for nav, heading, text in [('Insights', 'Insights', 'Friction hotspots'),
                                            ('Approvals & input', 'Approvals', 'Pending approvals and input'),
                                            ('System', 'System', 'Configuration checks')]:
                    page.get_by_role('link', name=nav, exact=True).click()
                    expect(page.get_by_role('heading', name=heading, exact=True)).to_be_visible()
                    expect(page.get_by_role('heading', name=text, exact=True)).to_be_visible()
                page.get_by_role('link', name='Approvals & input', exact=True).click()
                other = page.get_by_role('button', name='Other blocked Runs (1)', exact=True)
                expect(other).to_have_attribute('aria-expanded', 'false')
                panel_id = other.get_attribute('aria-controls')
                self.assertIsNotNone(panel_id)
                panel = page.locator(f'[id="{panel_id}"]')
                expect(panel).to_be_hidden()
                other.click()
                expect(other).to_have_attribute('aria-expanded', 'true')
                expect(panel.get_by_role('listitem')).to_have_count(1)
                expect(page.locator('details, summary')).to_have_count(0)
                self.assertEqual(errors, [])
                self.assertEqual(writes, [])
            finally:
                browser.close()

    @unittest.skipUnless(os.environ.get('EVOLIS_TEST_BROWSER') == '1', 'set EVOLIS_TEST_BROWSER=1')
    def test_run_sidebar_reuses_filtered_workset_without_a_document_or_list_reload(self):
        from playwright.sync_api import expect, sync_playwright

        rows: list[dict[str, object]] = [dict(run_id=f'{i:032x}', revision=11, workflow_id='delivery', activity='active',
                     control_state='active', state='R', current_task='develop', created_at=None,
                     updated_at=None, summary=f'Work item {i}', status_label='宿主状态失效或降级') for i in range(10)]
        rows[8].update(revision=48, activity='pending_wake', control_state='session_ended',
                       execution_state='stale_degraded', execution_reason='session_ended', wake_delivery={
                           'state': 'rejected', 'reason': 'session_not_local', 'backoff_seconds': 960,
                           'retry_at': datetime(2026, 12, 11, 12, tzinfo=timezone.utc),
                       })
        payloads = {'/runs': RunPage.model_validate(dict(items=rows, next_cursor=None, total=10)).model_dump(mode='json')}
        for row in rows:
            payloads['/runs/' + str(row['run_id'])] = RunDetail.model_validate(dict(
                row, task_states={'develop': 'R'}, pending_interaction=None, queued_delegation=None,
                wait_cause=None)).model_dump(mode='json')
        list_reads = []

        def api(route):
            parts = urlsplit(route.request.url)
            path = parts.path.removeprefix('/api/v1/profiles/evolis')
            if path == '/runs':
                list_reads.append(parts.query)
                if parts.query == 'limit=1&view=lite':
                    route.fulfill(content_type='application/vnd.evolis.run-lite+json',
                                  body=json.dumps(dict(items=[], total=51, active=10, awaiting_human=41,
                                                       answerable_count=2,
                                                       complete=True, next_cursor=None)))
                    return
            if path in payloads:
                route.fulfill(json=payloads[path])
            else:
                route.fulfill(status=204, body='')

        with patch.object(dashboard_react, 'BUNDLE_ROOT', PACKAGED_BUNDLE), sync_playwright() as browser_api:
            browser = browser_api.chromium.launch()
            try:
                page = browser.new_page(viewport={'width': 1440, 'height': 400})
                page.route('**/api/v1/**', api)
                root = self.server.url + '/p/evolis/next'
                page.goto(root + '/runs?sort=updated_desc&workflow_id=delivery')
                table = page.get_by_role('table', name='Runs')
                expect(table.get_by_role('link', name='Work item 9', exact=True)).to_be_visible()
                refused = 'Host session ended · Wake delivery refused'
                expect(table.get_by_text(refused, exact=True)).to_be_visible()
                page.evaluate('window.__runWorkbenchSentinel = 42')
                page.locator('.run-list').evaluate('el => { el.scrollTop = el.scrollHeight }')
                scroll_y = page.locator('.run-list').evaluate('el => el.scrollTop')
                self.assertGreater(scroll_y, 0)
                table.get_by_role('link', name='Work item 9', exact=True).click()
                page.locator('.run-pane').get_by_role('link', name='Full trace', exact=False).click()
                rail = page.get_by_role('navigation', name='Switch Run')
                expect(rail.get_by_role('link', name='Work item 9')).to_have_attribute('aria-current', 'page')
                self.assertEqual(rail.get_by_role('list').get_by_role('link').all_text_contents(),
                                 [f'Work item {i}' for i in range(10)])
                expect(rail.get_by_text(refused, exact=True)).to_be_visible()
                rail.get_by_role('link', name='Work item 8', exact=True).click()
                detail = page.get_by_role('complementary', name='Run details')
                expect(detail.get_by_text(refused, exact=True)).to_be_visible()
                expect(detail.get_by_text('session_not_local', exact=True)).to_be_visible()
                expect(detail.get_by_text('Recorded backoff: 960 s', exact=True)).to_be_visible()
                rail.get_by_role('link', name='Work item 7', exact=True).click()
                expect(page.get_by_role('heading', name='Work item 7', exact=True)).to_be_visible()
                expect(page.get_by_role('complementary', name='Run details').get_by_text(
                    'Execution unverified', exact=True)).to_be_visible()
                self.assertIn('sort=updated_desc', page.url)
                self.assertIn('workflow_id=delivery', page.url)
                rail.get_by_role('link', name='Back to runs').click()
                expect(table.get_by_role('link', name='Work item 7')).to_have_attribute('aria-current', 'page')
                self.assertEqual(page.evaluate('window.__runWorkbenchSentinel'), 42)
                self.assertGreaterEqual(page.locator('.run-list').evaluate('el => el.scrollTop'), scroll_y - 2)
                approvals = page.get_by_role('link', name='Approvals & input', exact=True)
                expect(approvals.locator('.approval-count')).to_have_text('2')
                for theme, color in [('light', 'rgb(153, 83, 3)'), ('dark', 'rgb(255, 197, 115)')]:
                    page.evaluate('(theme) => { document.documentElement.dataset.theme = theme }', theme)
                    for element in (approvals, approvals.locator('.approval-count')):
                        expect(element).to_have_css('background-color', 'rgba(0, 0, 0, 0)')
                        expect(element).to_have_css('color', color)
                self.assertCountEqual(list_reads, ['limit=1&view=lite',
                                                   'sort=updated_desc&workflow_id=delivery&view=workbench'])
            finally:
                browser.close()