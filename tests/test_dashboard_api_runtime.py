"""Exercise the combined Dashboard on an actual loopback HTTP listener."""

import json
import os
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from http.client import HTTPConnection, IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from time import time
from unittest import skipUnless
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit

import test_dashboard_discovery as dashboard_discovery
import test_dashboard_react as fixtures
import test_interaction_recovery as recovery_fixtures

from evolis.adapters.hermes import updates
from evolis.connectors.multica.multica_integration import save_config
from evolis.contracts.dashboard import RunDetail, RunPage, openapi_json
from evolis.core.checkout import Checkout
from evolis.core.continuation import pending_clarify_wake
from evolis.core.session_binding import Caller, SessionBinding
from evolis.core.trajectory.trajectory import TrajectoryStore
from evolis.core.workflow import CapabilityRegistry
from evolis.surfaces.dashboard.dashboard import DashboardServer
from evolis.surfaces.dashboard.dashboard_runs import RunViews
from evolis.workflows.development.builtin_pipeline import DECLINE


MOUNT = '/evolis'
PROXY_TOKEN = 'operator-test-token-with-32-bytes'
RUNNING_VERSION, RELEASES = dashboard_discovery.RUNNING_VERSION, dashboard_discovery.RELEASES


def post_json(url, payload, headers):
    target = urlsplit(url)
    with closing(HTTPConnection(target.netloc, timeout=5)) as connection:
        connection.request('POST', target.path, json.dumps(payload), {'Content-Type': 'application/json', **headers})
        reply = connection.getresponse()
        return reply.status, json.loads(reply.read())


class OperatorProxy(BaseHTTPRequestHandler):
    """Test the production proxy contract on a real socket without changing a service."""

    upstream: DashboardServer

    def do_GET(self):
        self.forward()

    def do_POST(self):
        self.forward()

    def log_message(self, *_args):
        pass

    def forward(self):
        if not self.path.startswith(MOUNT + '/') or self.headers.get('Cookie') != 'operator=fixture':
            self.send_error(403)
            return
        # The proxy authenticates the Cookie; the Dashboard only sees its private attestation.
        allowed = {'content-length', 'content-type', 'origin', 'sec-fetch-site', 'x-evolis-csrf'}
        headers = {name: value for name, value in self.headers.items() if name.lower() in allowed}
        headers['X-Evolis-Operator-Proxy'] = PROXY_TOKEN
        data = self.rfile.read(int(self.headers.get('Content-Length', '0'))) if self.command == 'POST' else None
        conn = HTTPConnection('127.0.0.1', self.upstream.server_port, timeout=10)
        try:
            conn.request(self.command, self.path.removeprefix(MOUNT), body=data, headers=headers)
            reply = conn.getresponse()
            self.send_response(reply.status)
            for name, value in reply.getheaders():
                if name.lower() not in ('connection', 'transfer-encoding'):
                    self.send_header(name, value)
            self.end_headers()
            while chunk := reply.read1(8192):
                self.wfile.write(chunk)
        except (OSError, IncompleteRead):
            pass  # Browser navigation closes the prior page's SSE socket.
        finally:
            conn.close()


class CombinedDashboardTests(dashboard_discovery.DashboardHTTPCase):
    def test_contract_routes_and_legacy_share_listener(self):
        code, headers, spec = self.get('/openapi.json')
        self.assertEqual((code, spec), (200, openapi_json().encode()))
        self.assertEqual(headers['Cache-Control'], 'no-store')
        base = '/api/v1/profiles/evolis'
        code, _, data = self.get(base + '/runs')
        self.assertEqual(code, 200)
        self.assertEqual(RunPage.model_validate_json(data).items[0].run_id, self.run_id)
        for path in ('/p/evolis/next/runs', '/p/evolis/legacy/runs', '/p/evolis/runs'):
            self.assertEqual(self.get(path)[0], 200)
        for path, expected in ((base + '/runs?limit=0', 400), (base + '/absent', 404)):
            status, _, body = self.get(path)
            self.assertEqual(status, expected)
            self.assertEqual(set(json.loads(body)), {'code', 'message'})
        headers = {'Origin': 'https://other.example.test'}
        self.assertEqual(self.get(base + '/runs', headers)[0], 403)
        fixtures.build_bundle(self.bundle)
        self.assertEqual(self.get(fixtures.SCRIPT)[2], fixtures.SCRIPT_BYTES)
        for page in ('runs', 'insights', 'approvals', 'system', f'runs/{self.run_id}'):
            status, headers, body = self.get('/p/evolis/' + page)
            self.assertEqual(status, 200)
            self.assertIn("script-src 'self'", headers['Content-Security-Policy'])
            self.assertIn(fixtures.SCRIPT.encode(), body)
            self.assertIn(b'<meta name="evolis-csrf" content="">', body)
        self.assertEqual(self.get('/?q=demo')[1]['Location'], '/p/default/runs?q=demo')
        self.assertEqual(self.get('/p/evolis')[1]['Location'], '/p/evolis/runs')
        self.assertNotIn(fixtures.SCRIPT.encode(), self.get('/legacy')[2])
        self.assertIn(f'/p/evolis/legacy/runs/{self.run_id}'.encode(), self.get('/p/evolis/legacy/runs')[2])

    def record_task_fixture(self, content):
        root = self.root / 'profiles' / 'evolis'
        checkout = Checkout(SessionBinding(root), {})
        caller = Caller('fixture', 'route')
        self.assertTrue(checkout.submit(caller, 'A', 'claim')['accepted'])
        staged = root / 'evolis' / 'evidence' / self.run_id / 'local-report.txt'
        staged.parent.mkdir(parents=True)
        staged.write_bytes(content)
        evidence = {'report': {'kind': 'file', 'ref': staged.name},
                    'reference': {'kind': 'url', 'ref': 'https://example.test/report'}}
        self.assertTrue(checkout.record_evidence(caller, 'A', {'private': 'not-exported'}, evidence)['recorded'])
        return staged

    def test_task_evidence_reads_only_committed_references_in_the_selected_profile(self):
        staged = self.record_task_fixture(b'a' * (64 * 1024 - 1) + '验'.encode() + b' tail')
        base = f'/api/v1/profiles/evolis/runs/{self.run_id}/tasks/A'
        status, _, body = self.get(base)
        self.assertEqual(status, 200)
        self.assertNotIn(b'not-exported', body)
        self.assertNotIn(staged.name.encode(), body)
        self.assertEqual(json.loads(body)['evidence'], [
            {'name': 'reference', 'kind': 'url', 'source': 'recorded', 'url': 'https://example.test/report'},
            {'name': 'report', 'kind': 'file', 'source': 'recorded', 'url': None},
        ])
        preview = base + '/evidence?source=recorded&name=report'
        status, _, body = self.get(preview)
        self.assertEqual((status, json.loads(body)), (200, {'text': 'a' * (64 * 1024 - 1), 'truncated': True}))
        self.assertEqual(self.get(base + '/evidence')[0], 400)
        self.assertEqual(self.get(base + '/evidence?name=report')[0], 404)
        self.assertEqual(self.get(preview.replace('/profiles/evolis/', '/profiles/default/'))[0], 404)
        self.assertEqual(self.get(preview, {'Origin': 'https://other.example.test'})[0], 403)
        staged.unlink()
        self.assertEqual(self.get(preview)[0], 404)

    def test_workflow_override_is_revision_bound_and_read_back(self):
        site = self.browser_site(self.root / 'profiles' / 'evolis', True)
        path = '/api/v1/profiles/default/assets/workflow/evolis-development/configuration'
        headers = {'Origin': site.removesuffix(MOUNT), 'Cookie': 'operator=fixture',
                   'X-Evolis-CSRF': self.server.run_action_token}
        self.assertEqual(self.get(path)[0], 403)
        target = urlsplit(site + path)

        def get_override():
            with closing(HTTPConnection(target.netloc, timeout=5)) as connection:
                connection.request('GET', target.path, headers={'Cookie': 'operator=fixture'})
                reply = connection.getresponse()
                self.assertEqual(reply.status, 200)
                return json.loads(reply.read())

        before = get_override()
        change = {**before, 'override_json': json.dumps({'schema': 'evolis.workflow-config/v1',
                                                       'require_remote_preview': False})}
        self.assertEqual(post_json(site + path, change, {**headers, 'X-Evolis-CSRF': ''})[0], 403)
        self.assertEqual(get_override(), before)
        status, saved = post_json(site + path, change, headers)
        self.assertEqual(status, 200)
        self.assertNotEqual(saved['revision'], before['revision'])
        self.assertEqual(json.loads(saved['override_json']), json.loads(change['override_json']))
        self.assertEqual(get_override(), saved)
        self.assertEqual(post_json(site + path, change, headers)[0], 409)
        self.assertEqual(get_override(), saved)

    def test_top_level_profile_resolution_errors_are_contained(self):
        fixtures.build_bundle(self.bundle)
        for error in (ValueError, OSError):
            with patch.object(type(self.server.run_views), 'resolve', side_effect=error('private-profile-path')):
                for path in ('/', '/runs', '/legacy'):
                    with self.subTest(path=path, error=error):
                        status, headers, body = self.get(path)
                        self.assertEqual((status, headers['Cache-Control'], body), (500, 'no-store', b''))

    def test_json_mutations_require_operator_proxy_even_with_local_origin_and_csrf(self):
        recovery = recovery_fixtures.RecoveryTests()
        self.addCleanup(recovery.doCleanups)
        case, _, _, _, waiting = recovery.protected_wait(issued_at=int(time()))
        offer = waiting['decisions'][-1]
        base = '/api/v1/profiles/default'
        answer = f'{base}/runs/{case.run_id}/interactions/{offer["interaction_id"]}/answer'
        payload = dict(kind='approval', decision='decline', claim_id=offer['claim_id'],
                       expected_revision=waiting['revision'])
        restart = base + '/system/restart'
        with patch.object(RunViews, 'restart_supervisor', create=True) as supervisor:
            for proxied in (False, True):
                with self.subTest(proxy_configured=proxied):
                    site = self.browser_site(case.binding.profile_root, proxied)
                    direct = self.server.url
                    headers = {'Origin': direct, 'X-Evolis-CSRF': self.server.run_action_token}
                    for path, data in ((answer, payload), (restart, {'component': 'daemon'})):
                        status, body = post_json(direct + path, data, headers)
                        self.assertEqual((status, body['code']), (403, 'forbidden'))
                    self.assertEqual(case.read()['revision'], waiting['revision'])
                    supervisor.assert_not_called()
            headers |= {'Origin': site.removesuffix(MOUNT), 'Cookie': 'operator=fixture', 'Sec-Fetch-Site': 'same-origin'}
            status, body = post_json(site + answer, payload, headers)
            self.assertEqual((status, body['interaction_id']), (200, offer['interaction_id']))
            snapshot = case.read()
            self.assertEqual(snapshot['revision'], body['revision'])
            result = snapshot['decisions'][len(waiting['decisions'])]
            self.assertEqual(result['interaction_result']['responses'][0]['user_response'], DECLINE)
            self.assertEqual(post_json(site + restart, {'component': 'daemon'}, headers),
                             (202, {'component': 'daemon', 'status': 'accepted'}))
            supervisor.assert_called_once_with(case.binding.profile_root.resolve())

        # A previously persisted transport cooldown must not disable the
        # React action; the current owner applies its own scoped cooldown.
        pending = pending_clarify_wake(case.read(), ())
        assert pending is not None
        committed = case.append({'kind': 'clarify_wake_reserved', 'attempt_id': 'legacy',
                                 'delivery_id': pending['delivery_id'], 'next_retry_at': time() + 300})
        target = urlsplit(f'{site}{base}/runs/{case.run_id}/actions')
        with closing(HTTPConnection(target.netloc, timeout=5)) as conn:
            conn.request('GET', target.path, headers={'Cookie': 'operator=fixture'})
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            self.assertTrue(json.loads(response.read())['wake'])
        wake = f'{site}{base}/runs/{case.run_id}/wake'
        self.assertEqual(post_json(wake, {'expected_revision': committed['revision']}, headers)[0], 200)
        self.assertEqual(case.read()['revision'], committed['revision'])

    def test_authenticated_legacy_alias_keeps_the_previous_approval_form_and_post(self):
        fixtures.build_bundle(self.bundle)
        recovery = recovery_fixtures.RecoveryTests()
        self.addCleanup(recovery.doCleanups)
        case, facts, _, _, waiting = recovery.protected_wait(issued_at=int(time()))
        origin = 'https://operator.example.test'
        with patch.dict(os.environ, EVOLIS_DASHBOARD_ACTION_ORIGIN=origin,
                        EVOLIS_DASHBOARD_OPERATOR_PROXY_TOKEN=PROXY_TOKEN, EVOLIS_DASHBOARD_OPERATOR_BASE_PATH=MOUNT):
            self.start(DashboardServer(0, data_root=case.binding.profile_root))
        path = f'/p/default/legacy/runs/{case.run_id}'
        headers = {'X-Evolis-Operator-Proxy': PROXY_TOKEN, 'Origin': origin, 'Sec-Fetch-Site': 'same-origin',
                   'Sec-Fetch-Mode': 'navigate', 'Sec-Fetch-User': '?1'}
        status, _, body = self.get(path, headers)
        self.assertEqual(status, 200)
        self.assertIn(f'action="{case.run_id}/interaction"'.encode(), body)
        self.assertIn(str(facts['head_sha']).encode(), body)
        wait = waiting['decisions'][-1]
        data = urlencode(dict(csrf=self.server.run_action_token, revision=waiting['revision'], run_id=case.run_id,
                              interaction_id=wait['interaction_id'], claim_id=wait['claim_id'], answer_0=DECLINE))
        with closing(self.connection()) as conn:
            conn.request('POST', path + '/interaction', data,
                         {**headers, 'Content-Type': 'application/x-www-form-urlencoded'})
            response = conn.getresponse()
            self.assertEqual((response.status, response.headers['Location']), (303, '../' + case.run_id))
        result = case.read()['decisions'][len(waiting['decisions'])]
        self.assertEqual(result['interaction_result']['responses'][0]['user_response'], DECLINE)

    def test_sse_emits_a_committed_change_without_blocking_html(self):
        connection = self.connection()
        connection.request('GET', '/api/v1/profiles/evolis/events')
        with connection.getresponse() as reply:
            self.assertIn('text/event-stream', reply.headers['Content-Type'])
            self.assertEqual(reply.readline(), b': connected\n')
            self.assertEqual(reply.readline(), b'\n')
            self.assertEqual(self.get('/p/evolis/legacy/runs')[0], 200)
            binding = SessionBinding(self.root / 'profiles' / 'evolis')
            changed = binding.run(Caller('fresh-fixture', 'fresh-route'), {'workflow_name': 'demo'},
                                  CapabilityRegistry({}, {}))['run_id']
            found = []
            for _ in range(3):
                self.assertEqual(reply.readline(), b'event: invalidate\n')
                found.append(json.loads(reply.readline().removeprefix(b'data: ')))
                self.assertEqual(reply.readline(), b'\n')
            self.assertIn({'resource': 'run', 'run_id': changed}, found)
        connection.close()

    def test_shutdown_closes_idle_sse_before_grace_period(self):
        connection = self.connection()
        connection.request('GET', '/api/v1/profiles/evolis/events')
        with connection.getresponse() as reply:
            self.assertEqual(reply.readline(), b': connected\n')
            self.assertEqual(reply.readline(), b'\n')
            connection.sock.settimeout(3)
            self.server.update_check.shutdown()
            self.assertEqual(reply.read(), b'')

    def test_sse_detects_indexed_trajectory_activity_without_reading_log(self):
        store = TrajectoryStore(self.root / 'profiles' / 'evolis')
        store.append(track='agent', kind='tool.started', trajectory_id='fixture', run_id=self.run_id)
        connection = self.connection()
        with patch.object(TrajectoryStore, 'published_events', side_effect=AssertionError('SSE read the log')):
            connection.request('GET', '/api/v1/profiles/evolis/events')
            with connection.getresponse() as reply:
                self.assertEqual(reply.readline(), b': connected\n')
                self.assertEqual(reply.readline(), b'\n')
                store.append(track='agent', kind='tool.finished', trajectory_id='fixture', run_id=self.run_id)
                for expected in ({'resource': 'insights', 'run_id': None},
                                 {'resource': 'trajectory', 'run_id': self.run_id}):
                    self.assertEqual(reply.readline(), b'event: invalidate\n')
                    self.assertEqual(json.loads(reply.readline().removeprefix(b'data: ')), expected)
                    self.assertEqual(reply.readline(), b'\n')

    def test_live_run_detail_reports_only_current_delegation_facts(self):
        root = self.root / 'profiles' / 'evolis'
        binding = SessionBinding(root)
        store = binding.store
        self.assertTrue(Checkout(binding, {}).submit(Caller('fixture', 'route'), 'A', 'claim')['accepted'])
        snapshot = store.read(self.run_id)
        control = snapshot['control']
        owner = control['claims']['A']
        workspace = '12345678-1234-1234-1234-123456789000'
        issue = '12345678-1234-1234-1234-123456789001'
        server = 'https://tracker.example.test:8443/platform'
        expected_url = f'{server}/sandbox/issues/{issue}'
        connection = dict(
            label='Fixture', server_url=server, auth={'type': 'cli_profile'},
            workspace_policy='allowlist', allowed_workspace_ids=[workspace])
        config = dict(enabled=True, default_connection='fixture', connections={'fixture': connection})
        save_config(root, config)
        snapshot = store.commit(self.run_id, expected_revision=snapshot['revision'], task_states={}, decision=dict(
            kind='task_tool_finished', status='ok', tool_name='evolis_multica_issue_bind', task_name='A', **owner,
            multica_binding=dict(connection='fixture', connection_fingerprint='committed-fixture',
                                 workspace_id=workspace, issue_id=issue)))
        target = dict(workspace_id=workspace, issue_id=issue, secret='hidden-target')
        current = dict(kind='external_operation_started', task_name='A', status='waiting',
                       provider='multica-review', operation_id='current', started_at=1,
                       retry_count=2, target=target, issue_url=expected_url, **owner)
        control['await'] = dict(operation_id='current', handle={'capability': 'hidden-capability'})
        snapshot = store.commit(self.run_id, expected_revision=snapshot['revision'], task_states={'A': 'Q'},
                                decision=current, control=control)
        snapshot = store.commit(self.run_id, expected_revision=snapshot['revision'], task_states={},
                                decision={**current, 'claim_id': 'stale-claim', 'retry_count': 97, 'started_at': 0})
        path = '/api/v1/profiles/evolis/runs/' + self.run_id
        index = TrajectoryStore(root).index
        index.unlink()
        with (patch('subprocess.run', side_effect=AssertionError('Dashboard GET ran a provider command')),
              patch('evolis.surfaces.dashboard_api.read_delegation.datetime', wraps=datetime) as clock):
            clock.now.return_value = datetime.fromtimestamp(11, timezone.utc)
            code, _, body = self.get(path)
        self.assertEqual(code, 200)
        wait = RunDetail.model_validate_json(body).queued_delegation
        assert wait is not None
        self.assertEqual((wait.target, wait.issue_url, wait.retry_count), ('Multica review', expected_url, 2))
        self.assertEqual(wait.wait_duration_ms, 10_000)
        self.assertNotIn(b'hidden-', body)
        self.assertFalse(index.exists())
        self.assertEqual(store.read(self.run_id), snapshot)

        connection['allowed_workspace_ids'] = []
        save_config(root, config)
        blocked_link = json.loads(self.get(path)[2])['queued_delegation']
        self.assertIsNone(blocked_link['issue_url'])
        self.assertEqual(blocked_link['retry_count'], 2)

        del control['await']
        store.commit(self.run_id, expected_revision=snapshot['revision'], task_states={'A': 'R'}, control=control,
                     decision={**current, 'kind': 'external_operation_finished', 'status': 'finished'})
        self.assertIsNone(json.loads(self.get(path)[2])['queued_delegation'])

    def test_config_polling_invalidates_owner_system_without_rebinding(self):
        base = '/api/v1/profiles/default'
        other = '/api/v1/profiles/evolis'
        config = self.root / 'evolis.yaml'
        config.write_text('dashboard: {listen_port: 0}\n', encoding='utf-8')
        self.start(DashboardServer(None, data_root=self.root))

        def system(path):
            code, _, body = self.get(path + '/system')
            self.assertEqual(code, 200)
            return json.loads(body)

        def publish(reply, text):
            staged = config.with_suffix('.tmp')
            staged.write_text(text, encoding='utf-8')
            staged.replace(config)
            self.assertEqual(reply.readline(), b'event: invalidate\n')
            self.assertEqual(json.loads(reply.readline().removeprefix(b'data: ')),
                             {'resource': 'system', 'run_id': None})
            self.assertEqual(reply.readline(), b'\n')
            return system(base)

        self.assertIs(system(base)['restart_required'], False)
        connection = self.connection()
        connection.request('GET', base + '/events')
        with connection.getresponse() as reply:
            self.assertEqual(reply.readline(), b': connected\n')
            self.assertEqual(reply.readline(), b'\n')
            live = publish(reply, 'dashboard: {listen_port: 0}\ndaemon: {connect_timeout_ms: 700}\n')
            self.assertIs(live['restart_required'], False)
            live = publish(reply, 'dashboard: {listen_port: 12345}\n')
            self.assertIs(live['restart_required'], True)
            self.assertEqual(live['ports'], [{'component': 'dashboard', 'port': self.server.server_port}])
            invalid = publish(reply, 'dashboard: {listen_host: DO-NOT-LEAK-INVALID-VALUE}\n')
            self.assertIs(invalid['restart_required'], True)
            self.assertEqual(invalid['config_errors'], [{'component': 'dashboard', 'code': 'invalid_config'}])
            self.assertIsNone(system(other)['restart_required'])
            self.assertEqual(system(other)['config_errors'], [])
            self.assertEqual(self.get(base + '/system', {'Host': 'localhost'})[0], 403)
            self.assertEqual(self.get('/p/evolis/legacy/runs', {'Host': 'localhost'})[0], 403)
            self.assertEqual(self.get('/p/evolis/legacy/runs')[0], 200)
            unsupported = publish(reply, 'dashboard: {listen_port: 0, exposure_mode: tailscale_serve, '
                                  'public_origin: https://demo.tailnet.ts.net:8443, '
                                  'allow_tailscale_users: [operator@example.com]}\n')
            self.assertIs(unsupported['restart_required'], True)
            self.assertEqual(unsupported['config_errors'], [{'component': 'dashboard', 'code': 'unsupported_config'}])
            self.assertEqual(unsupported['ports'], live['ports'])
            recovered = publish(reply, 'dashboard: {listen_port: 0}\n')
            self.assertIs(recovered['restart_required'], False)
            self.assertEqual(recovered['config_errors'], [])
        connection.close()


    @skipUnless(os.environ.get('EVOLIS_TEST_BROWSER') == '1', 'set EVOLIS_TEST_BROWSER=1')
    def test_installed_frontend_reads_directly_and_answers_through_the_prefix(self):
        from playwright.sync_api import expect, sync_playwright

        from evolis.surfaces.dashboard import dashboard_react

        with ExitStack() as stack:
            stack.enter_context(patch.object(dashboard_react, 'BUNDLE_ROOT', fixtures.PACKAGED_BUNDLE))
            stack.enter_context(patch.object(updates, 'check_releases', return_value=RELEASES))
            browser = stack.enter_context(sync_playwright()).chromium.launch()
            stack.callback(browser.close)
            recovery = recovery_fixtures.RecoveryTests()
            self.addCleanup(recovery.doCleanups)
            for proxied in (False, True):
                with self.subTest(proxied=proxied):
                    case, facts, _, _, waiting = recovery.protected_wait(issued_at=int(time()))
                    site = self.browser_site(case.binding.profile_root, proxied)
                    page = browser.new_page()
                    if proxied:
                        self.assertEqual(page.goto(site + '/').status, 403)
                        page.context.add_cookies([{'name': 'operator', 'value': 'fixture', 'url': site + '/'}])
                    self.check_browser_pages(expect, page, site, case.run_id)
                    page.goto(f'{site}/p/default/runs/{case.run_id}')
                    page.get_by_role('link', name='Open approvals').click()
                    expect(page.get_by_text(f'Candidate {facts["head_sha"]}', exact=False)).to_be_visible()
                    if proxied:
                        with page.expect_response('**/interactions/*/answer') as response:
                            page.get_by_role('button', name='Decline', exact=True).click()
                        self.assertEqual(response.value.status, 200)
                        self.assertTrue(response.value.url.startswith(site + '/api/v1/'))
                        expect(page.get_by_text('Answer recorded at revision', exact=False)).to_be_visible()
                        expect(page.get_by_text('No pending interaction is visible', exact=False)).to_be_visible()
                        result = case.read()['decisions'][len(waiting['decisions'])]
                        self.assertEqual(result['interaction_result']['responses'][0]['user_response'], DECLINE)
                    else:
                        expect(page.get_by_role('button', name='Approve', exact=True)).to_have_count(0)
                        expect(page.get_by_role('button', name='Decline', exact=True)).to_have_count(0)
                        self.assertEqual(case.read()['revision'], waiting['revision'])
                    page.get_by_role('link', name='Open legacy Run', exact=True).click()
                    self.assertIn('/legacy/runs/', page.url)
                    expect(page.get_by_role('link', name='Legacy page')).to_have_count(0)
                    page.close()

    def browser_site(self, profile_root, proxied):
        if not proxied:
            return self.start(DashboardServer(0, data_root=profile_root, running_version=RUNNING_VERSION)).url
        proxy = ThreadingHTTPServer(('127.0.0.1', 0), OperatorProxy)
        self.addCleanup(proxy.server_close)
        origin = f'http://127.0.0.1:{proxy.server_port}'
        with patch.dict(os.environ, EVOLIS_DASHBOARD_ACTION_ORIGIN=origin,
                        EVOLIS_DASHBOARD_OPERATOR_PROXY_TOKEN=PROXY_TOKEN, EVOLIS_DASHBOARD_OPERATOR_BASE_PATH=MOUNT):
            upstream = self.start(DashboardServer(0, data_root=profile_root, running_version=RUNNING_VERSION))
        # Each proxy is private to this test; never share an upstream across proxy instances.
        proxy.RequestHandlerClass = type('BoundOperatorProxy', (OperatorProxy,), {'upstream': upstream})
        thread = Thread(target=proxy.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(proxy.shutdown)
        return origin + MOUNT

    def check_browser_pages(self, expect, page, site, run):
        with (page.expect_response('**/api/v1/profiles/default/runs*') as response,
              page.expect_response('**/api/v1/profiles/default/events') as stream,
              page.expect_response('**/api/v1/profiles/default/release-notice') as notice):
            page.goto(site + '/')
        self.assertEqual(response.value.status, 200)
        self.assertEqual((stream.value.status, stream.value.url), (200, site + '/api/v1/profiles/default/events'))
        self.assertEqual((notice.value.status, notice.value.url, notice.value.request.method),
                         (200, site + '/api/v1/profiles/default/release-notice', 'GET'))
        self.assertEqual(page.url, site + '/p/default/runs')
        expect(page.get_by_text(run[:8], exact=True)).to_be_visible()
        header = page.get_by_role('banner')
        expect(header.get_by_role('status')).to_have_text('Evolis 0.4.1 (preview) is available; running 0.4.0.')
        expect(header.get_by_role('link', name='Legacy page', exact=True)).to_have_count(0)
        for nav, heading in (('Insights', 'Friction hotspots'),
                             ('Approvals & input', 'Pending approvals and input'),
                             ('System', 'Configuration checks')):
            page.get_by_role('link', name=nav, exact=True).click()
            expect(page.get_by_role('heading', name=heading, exact=True)).to_be_visible()
            self.assertTrue(page.url.startswith(site + '/p/default/'))
