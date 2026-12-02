"""HTTP and opt-in browser tests for operator Run cancellation."""

from http.client import HTTPConnection
import os
from pathlib import Path
import re
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlencode, urljoin, urlsplit

from evolis.checkout import Checkout
from evolis.dashboard import DashboardServer
from evolis.session_binding import Caller, SessionBinding, terminal_state
from evolis.workflow import CapabilityRegistry
import test_dashboard_runs as fixtures


PROXY = 'X-Evolis-Operator-Proxy'
TOKEN = 'fixture-' + 'a' * 32
ORIGIN = 'https://operator.example.test'
SETTINGS = {'EVOLIS_DASHBOARD_ACTION_ORIGIN': ORIGIN,
            'EVOLIS_DASHBOARD_OPERATOR_PROXY_TOKEN': TOKEN,
            'EVOLIS_DASHBOARD_OPERATOR_BASE_PATH': '/operator'}
HEADERS = {PROXY: TOKEN, 'Origin': ORIGIN, 'Sec-Fetch-Site': 'same-origin',
           'Sec-Fetch-Mode': 'navigate', 'Sec-Fetch-User': '?1',
           'Content-Type': 'application/x-www-form-urlencoded'}


def request(url, method, path, headers=None, body=None):
    conn = HTTPConnection(urlsplit(url).netloc, timeout=5)
    try:
        conn.request(method, path, headers=headers or {}, body=body)
        response = conn.getresponse()
        return response.status, response.headers, response.read().decode()
    finally:
        conn.close()


class CancellationFixture(unittest.TestCase):
    root: Path
    binding: SessionBinding
    checkout: Checkout
    registry: CapabilityRegistry
    setUp = fixtures.DashboardRunTests.setUp
    create = fixtures.DashboardRunTests.create


class CancellationHTTPTests(CancellationFixture):
    def test_scoped_operator_confirmation_and_revision_fences(self):
        actor, run_id = self.create(1)
        store = self.binding.store
        path = f'/p/default/runs/{run_id}'
        endpoint = path + '/cancel'
        with patch.dict(os.environ, SETTINGS), fixtures.serving(data_root=self.root) as url:
            for headers in ({}, {PROXY: 'wrong'}, {PROXY: TOKEN}):
                target = path if headers != {PROXY: TOKEN} else f'/runs/{run_id}'
                status, _, html = request(url, 'GET', target, headers)
                self.assertEqual(status, 200)
                self.assertNotIn('id="run-cancel"', html)
            self.assertEqual(request(url, 'GET', endpoint, HEADERS)[0], 404)
            status, response_headers, html = request(url, 'GET', path, {PROXY: TOKEN})
            self.assertEqual(status, 200)
            self.assertEqual(response_headers['Cache-Control'], 'no-store')
            match = re.search(rf'<form method="post" action="{run_id}/cancel">(.*?)</form>', html, re.S)
            assert match is not None
            form = match[1]
            fields = dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)">', form))
            self.assertNotIn('checked', form)
            self.assertNotIn('confirm', fields)
            fields['confirm'] = 'cancel'
            initial = store.read(run_id)
            self.assertEqual(fields['revision'], str(initial['revision']))

            def submit(*, headers=HEADERS, changes=None, target=endpoint, omitted=()):
                posted = {**fields, **(changes or {})}
                for key in omitted:
                    posted.pop(key)
                return request(url, 'POST', target, headers, urlencode(posted, doseq=True))

            for key in (PROXY, 'Origin'):
                for candidate in ({k: v for k, v in HEADERS.items() if k != key}, {**HEADERS, key: 'wrong'}):
                    with self.subTest(header=key, present=key in candidate):
                        self.assertEqual(submit(headers=candidate)[0], 403)
            self.assertEqual(submit(headers={**HEADERS, 'Sec-Fetch-Site': 'cross-site'})[0], 403)
            self.assertEqual(submit(changes={'csrf': 'wrong'})[0], 403)
            self.assertEqual(submit(target=endpoint + '?confirm=cancel')[0], 403)
            self.assertEqual(submit(omitted=('confirm',))[0], 400)
            self.assertEqual(submit(changes={'reason': 'a' * 1001})[0], 400)
            self.assertEqual(submit(changes={'prune_worktree': ['yes', 'yes']})[0], 400)
            self.assertEqual(submit(changes={'run_id': '0' * 32})[0], 409)
            self.assertEqual(submit(target='/runs/' + run_id + '/cancel')[0], 404)
            self.assertEqual(store.read(run_id), initial)

            self.assertTrue(self.checkout.submit(actor, 'A', 'claim')['accepted'])
            claimed = store.read(run_id)
            self.assertEqual(submit()[0], 409)
            self.assertEqual(store.read(run_id), claimed)
            fields['revision'] = str(claimed['revision'])
            with patch('evolis.dashboard_wake.detached_retry') as retry:
                status, reply, _ = submit(changes={'reason': 'Fixture cancellation'})
                retry.assert_not_called()
            self.assertEqual(status, 303)
            public_path = '/operator' + endpoint
            redirect = urlsplit(urljoin(ORIGIN + public_path, reply['Location'])).path
            self.assertEqual(redirect, '/operator' + path)
            status, _, rendered = request(url, 'GET', redirect.removeprefix('/operator'), {PROXY: TOKEN})
            self.assertEqual(status, 200)
            self.assertNotIn('id="run-cancel"', rendered)
            self.assertIn('已废弃', rendered)
            self.assertIn('永久停止执行', rendered)
            self.assertNotIn('暂停运行', rendered)
            self.assertIn('Run cancelled', rendered)
            status, _, legacy = request(url, 'GET', path + '?view=legacy', {PROXY: TOKEN})
            self.assertEqual(status, 200)
            self.assertIn('<strong>Run cancelled</strong>', legacy)
            self.assertIn('<option value="run_cancel">Run cancelled</option>', legacy)
            committed = store.read(run_id)
            self.assertEqual(terminal_state(committed), 'cancelled')
            self.assertFalse(committed['control']['execution_allowed'])
            self.assertEqual(committed['task_states'], claimed['task_states'])
            receipt = committed['decisions'][-1]
            self.assertEqual(receipt['source'], 'dashboard_operator_proxy')
            self.assertEqual(receipt['reason'], 'Fixture cancellation')
            self.assertEqual(submit()[0], 409)
            fields['revision'] = str(committed['revision'])
            self.assertEqual(submit()[0], 409)
            self.assertEqual(store.read(run_id), committed)

    def test_prune_is_opt_in_and_targets_the_resolved_profile(self):
        profile = self.root / 'profiles' / 'other'
        for asset in ('workflow/demo.yaml', 'task/card.yaml'):
            target = profile / asset
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((self.root / asset).read_bytes())
        (profile / 'config.yaml').write_text('{}\n', encoding='utf-8')
        binding = SessionBinding(profile)
        run_id = binding.run(Caller('other-session', 'other-route'), {'workflow_name': 'demo'}, self.registry)['run_id']
        path = f'/p/other/runs/{run_id}'
        with patch.dict(os.environ, SETTINGS), fixtures.serving(data_root=self.root) as url:
            with patch('evolis.run_cancel.cancel_run', return_value={'changed': True}) as cancel:
                status, _, html = request(url, 'GET', path, {PROXY: TOKEN})
                self.assertEqual(status, 200)
                match = re.search(r'name="csrf" value="([^"]+)"', html)
                assert match is not None
                fields = {'csrf': match[1], 'run_id': run_id, 'revision': '0',
                          'confirm': 'cancel', 'prune_worktree': 'yes'}
                self.assertEqual(request(url, 'POST', path.replace('/other/', '/default/') + '/cancel',
                                         HEADERS, urlencode(fields))[0], 404)
                self.assertEqual(request(url, 'POST', path + '/cancel', HEADERS, urlencode(fields))[0], 303)
                cancel.assert_called_once_with(profile.resolve(), run_id, reason=None, prune_worktree=True,
                                               source='dashboard_operator_proxy', expected_revision=0)


@unittest.skipUnless(os.environ.get('EVOLIS_TEST_BROWSER') == '1', 'set EVOLIS_TEST_BROWSER=1 for browser tests')
class CancellationBrowserTests(CancellationFixture):
    def test_two_step_form_and_redirect_on_mobile(self):
        from playwright.sync_api import expect, sync_playwright

        _, run_id = self.create(1)
        path = f'/p/default/runs/{run_id}'
        settings = {**SETTINGS, 'EVOLIS_DASHBOARD_OPERATOR_BASE_PATH': ''}
        with patch.dict(os.environ, settings), DashboardServer(0, data_root=self.root) as server:
            # Match the actual test socket; the browser supplies real Origin and Fetch Metadata.
            server.public_action_origin = server.url
            thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01})
            thread.start()
            try:
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch()
                    try:
                        page = browser.new_page(viewport={'width': 390, 'height': 844}, extra_http_headers={PROXY: TOKEN})
                        page.set_default_timeout(5000)
                        self.assertEqual(page.goto(server.url + path).status, 200)
                        button = page.get_by_role('button', name='确认取消运行')
                        expect(button).to_be_hidden()
                        page.get_by_text('取消运行', exact=True).click()
                        expect(button).to_be_visible()
                        expect(page.get_by_role('checkbox', name='移除干净的工作树（保留分支）')).not_to_be_checked()
                        self.assertIsNone(terminal_state(self.binding.store.read(run_id)))
                        page.get_by_role('textbox', name='取消原因（可选）').fill('Browser confirmation')
                        with page.expect_response(lambda response: response.request.method == 'POST') as pending:
                            button.click()
                        self.assertEqual(pending.value.status, 303)
                        expect(page).to_have_url(server.url + path)
                        expect(page.locator('#run-cancel')).to_have_count(0)
                        self.assertEqual(terminal_state(self.binding.store.read(run_id)), 'cancelled')
                    finally:
                        browser.close()
            finally:
                server.shutdown()
                thread.join()
