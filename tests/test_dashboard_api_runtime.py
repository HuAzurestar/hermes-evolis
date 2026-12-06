"""Exercise the combined Dashboard on an actual loopback HTTP listener."""

import json
import os
from datetime import datetime, timezone
from http.client import HTTPConnection
from pathlib import Path
from threading import Thread
from time import monotonic, sleep
from unittest import TestCase, skipUnless
from unittest.mock import patch

import test_dashboard_react as fixtures

from evolis.connectors.multica.multica_integration import save_config
from evolis.contracts.dashboard import RunDetail, RunPage, openapi_json
from evolis.core.checkout import Checkout
from evolis.core.session_binding import Caller, SessionBinding
from evolis.core.trajectory.trajectory import TrajectoryStore
from evolis.core.workflow import CapabilityRegistry
from evolis.surfaces.dashboard.dashboard import DashboardServer
from evolis.surfaces.dashboard_api.transport import run_dashboard


class CombinedDashboardTests(TestCase):
    enter_tempdir = fixtures.DashboardReactTests.enter_tempdir
    root: Path
    run_id: str

    def setUp(self):
        # Reuse the disposable Profile setup, but start the real FastAPI transport.
        fixtures.DashboardReactTests.setUp(self)

    def start(self, server):
        self.addCleanup(server.server_close)
        thread = Thread(target=run_dashboard, args=(server,), daemon=True)
        thread.start()
        self.addCleanup(self.stop, server, thread)
        self.server = server
        deadline = monotonic() + 8
        while monotonic() < deadline and thread.is_alive():
            try:
                if self.get('/openapi.json')[0] == 200:
                    return server
            except OSError:
                sleep(.025)
        self.fail('FastAPI Dashboard did not start')

    def stop(self, server, thread):
        if thread.is_alive():
            server.update_check.shutdown()
            thread.join(8)
        self.assertFalse(thread.is_alive())

    def connection(self):
        connection = HTTPConnection(server_host := self.server.server_address[0], self.server.server_port, timeout=5)
        self.assertEqual(server_host, '127.0.0.1')
        self.addCleanup(connection.close)
        return connection

    def get(self, path, headers=None):
        connection = self.connection()
        try:
            connection.request('GET', path, headers=headers or {})
            reply = connection.getresponse()
            return reply.status, reply.headers, reply.read()
        finally:
            connection.close()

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
        fixtures.DashboardReactTests.build(self)
        self.assertEqual(self.get(fixtures.SCRIPT)[2], fixtures.SCRIPT_BYTES)
        self.assertIn("script-src 'self'", self.get('/p/evolis/next/runs')[1]['Content-Security-Policy'])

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
    def test_installed_frontend_reads_committed_run_without_mock_api(self):
        from playwright.sync_api import expect, sync_playwright

        # Use the installed wheel's frontend instead of the fixture bundle.
        from evolis.surfaces.dashboard import dashboard_react
        from unittest.mock import patch

        with patch.object(dashboard_react, 'BUNDLE_ROOT', fixtures.PACKAGED_BUNDLE), sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                page = browser.new_page()
                with page.expect_response('**/api/v1/profiles/evolis/runs*') as response:
                    page.goto(self.server.url + '/p/evolis/next/runs')
                self.assertEqual(response.value.status, 200)
                expect(page.get_by_text('demo', exact=True).first).to_be_visible()
            finally:
                browser.close()
