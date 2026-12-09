"""Responsive Dashboard regression against the combined HTTP listener."""

import json
import os
from contextlib import ExitStack
from pathlib import Path
from unittest import TestCase, skipUnless
from unittest.mock import patch

import test_dashboard_api_runtime as runtime
import test_dashboard_projects as project_fixtures
from evolis.connectors.multica.multica_integration import save_config
from evolis.core.assets.asset_install import AssetManager
from evolis.core.checkout import Checkout
from evolis.core.config.profile import OWNER, OWNER_FILE
from evolis.core.interaction import begin_interaction
from evolis.core.session_binding import Caller, SessionBinding
from evolis.core.workflow import CapabilityRegistry
from evolis.surfaces.dashboard import dashboard_react
from evolis.surfaces.dashboard.dashboard import DashboardServer


def capture_layout(page, name):
    directory = os.environ.get('EVOLIS_TEST_SCREENSHOTS')
    if directory:
        path = Path(directory)
        path.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=path / f'{name}.png', animations='disabled', scale='css')


class DashboardLayoutTests(TestCase):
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

    @skipUnless(os.environ.get('EVOLIS_TEST_BROWSER') == '1', 'set EVOLIS_TEST_BROWSER=1')
    def test_cli_install_confirmation_uses_the_exact_checked_release(self):
        from playwright.sync_api import expect, sync_playwright
        from evolis.adapters.hermes.updates import Release

        fixture = runtime.CombinedDashboardTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        site = fixture.browser_site(fixture.root / 'profiles' / 'evolis', True)
        release = Release('v99.0.0', 'a' * 40)
        service = fixture.server.update_check
        with service.lock:
            service.result = {'stable': release}
        with (patch.object(dashboard_react, 'BUNDLE_ROOT', runtime.fixtures.PACKAGED_BUNDLE),
              patch('evolis.adapters.hermes.updates.assert_managed_tool'),
              patch('evolis.adapters.hermes.updates.check_releases', return_value={'stable': release}),
              patch('evolis.adapters.hermes.updates.remote_version', return_value=release.version),
              patch('evolis.adapters.hermes.updates.apply_release', return_value=None) as apply,
              sync_playwright() as playwright, playwright.chromium.launch() as browser):
            page = browser.new_page()
            page.set_default_timeout(5000)
            page.context.add_cookies([{'name': 'operator', 'value': 'fixture', 'url': site}])
            page.goto(site + '/p/default/system')
            review = page.get_by_role('button', name='Review stable installation')
            review.click()
            expect(page.get_by_text(f'Install stable 99.0.0 ({release.tag})?', exact=False)).to_be_visible()
            page.get_by_role('button', name='Cancel installation').click()
            apply.assert_not_called()
            review.click()
            with page.expect_response(lambda response: response.url.endswith('/updates/install')) as install:
                page.get_by_role('button', name='Confirm CLI installation').click()
            self.assertEqual(install.value.status, 202)
            self.assertEqual(install.value.request.post_data_json, dict(channel='stable', tag=release.tag,
                                                                       commit=release.commit, confirm='install'))
            expect(page.get_by_text('The updater completed or queued the update.', exact=False)).to_be_visible()
            apply.assert_called_once_with(release)

    @skipUnless(os.environ.get('EVOLIS_TEST_BROWSER') == '1', 'set EVOLIS_TEST_BROWSER=1')
    def test_same_profile_navigation_keeps_document_and_live_stream(self):
        from playwright.sync_api import expect, sync_playwright

        fixture = runtime.CombinedDashboardTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        site = fixture.start(DashboardServer(0, data_root=fixture.root)).url
        with (patch.object(dashboard_react, 'BUNDLE_ROOT', runtime.fixtures.PACKAGED_BUNDLE),
              sync_playwright() as playwright, playwright.chromium.launch() as browser):
            page = browser.new_page()
            page.set_default_timeout(5000)
            streams = []
            page.on('request', lambda request: streams.append(request.url) if request.resource_type == 'eventsource' else None)
            page.goto(site + '/p/evolis/runs')
            nav = page.get_by_role('navigation', name='Dashboard', exact=True)
            expect(page.get_by_role('heading', name='Runs', exact=True)).to_be_visible()
            page.evaluate('window.navigationFixture = true')
            nav.get_by_role('link', name='Insights', exact=True).click()
            expect(page.get_by_role('heading', name='Insights', exact=True)).to_be_visible()
            self.assertEqual(page.url, site + '/p/evolis/insights')
            page.go_back()
            expect(page.get_by_role('heading', name='Runs', exact=True)).to_be_visible()
            self.assertTrue(page.evaluate('window.navigationFixture === true'))
            self.assertEqual(len(streams), 1)

    @skipUnless(os.environ.get('EVOLIS_TEST_BROWSER') == '1', 'set EVOLIS_TEST_BROWSER=1')
    def test_session_link_and_copy_on_run_and_approval_views(self):
        from playwright.sync_api import expect, sync_playwright

        fixture = runtime.CombinedDashboardTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        root = fixture.root / 'profiles' / 'evolis'
        (root / 'config.yaml').write_text('dashboard:\n  public_url: https://hermes.example/agent\n')
        session = 'local-' + 'a' * 64
        caller = Caller(session, 'browser-fixture')
        binding = SessionBinding(root)
        run_id = binding.run(caller, {'workflow_name': 'demo'}, CapabilityRegistry({}, {}))['run_id']
        self.assertTrue(Checkout(binding, {}).submit(caller, 'A', 'claim')['accepted'])
        snap = binding.store.read(run_id)
        begin_interaction(binding.store, run_id, expected_revision=snap['revision'], task_name='A',
                          claim_id=snap['control']['claims']['A']['claim_id'], turn_id='test-turn',
                          call_id='test-call', reason='Input needed', mode='question',
                          questions=[dict(question='Continue?', kind='single_select', choices=['Yes', 'No'])])
        site = fixture.start(DashboardServer(0, data_root=fixture.root)).url
        destination = f'https://hermes.example/agent/chat?profile=evolis&resume={session}'
        command = f'hermes --profile evolis --tui --resume {session}'
        with (patch.object(dashboard_react, 'BUNDLE_ROOT', runtime.fixtures.PACKAGED_BUNDLE), sync_playwright() as pw):
            browser = pw.chromium.launch()

            context = browser.new_context(permissions=['clipboard-read', 'clipboard-write'])
            context.route('https://hermes.example/**', lambda route: route.fulfill(body='Destination fixture'))
            page = context.new_page()
            page.set_default_timeout(5000)
            for path in ('runs', f'runs/{run_id}', 'approvals'):
                page.goto(f'{site}/p/evolis/{path}')
                link = page.get_by_role('link', name='Open Session', exact=True)
                expect(link).to_have_attribute('href', destination)
                with page.expect_popup() as opened:
                    link.click()
                expect(opened.value).to_have_url(destination)
                opened.value.close()
                page.get_by_role('button', name='Copy resume command').click()
                expect(page.get_by_text('Resume command copied.', exact=True)).to_be_visible()
                self.assertEqual(page.evaluate('navigator.clipboard.readText()'), command)

    @skipUnless(os.environ.get('EVOLIS_TEST_BROWSER') == '1', 'set EVOLIS_TEST_BROWSER=1')
    def test_browser_restart_requires_confirmation_and_reports_acceptance_only(self):
        from playwright.sync_api import expect, sync_playwright

        fixture = runtime.CombinedDashboardTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        profile = fixture.root / 'profiles' / 'evolis'
        site = fixture.browser_site(profile, True)
        path = '/p/default/system'
        with (patch.object(dashboard_react, 'BUNDLE_ROOT', runtime.fixtures.PACKAGED_BUNDLE),
              sync_playwright() as playwright, playwright.chromium.launch() as browser):
            page = browser.new_page()
            page.set_default_timeout(5000)
            page.context.add_cookies([{'name': 'operator', 'value': 'fixture', 'url': site}])
            page.goto(site + path)
            start = page.get_by_role('button', name='Request daemon restart')
            unavailable = page.get_by_text('Restart is not available from this screen.', exact=False)
            expect(unavailable).to_be_visible()
            expect(start).to_have_count(0)
            with patch.object(runtime.RunViews, 'restart_supervisor', create=True) as supervisor:
                direct = browser.new_page()
                direct.goto(fixture.server.url + path)
                expect(direct.get_by_text('Restart is not available from this screen.', exact=False)).to_be_visible()
                expect(direct.get_by_role('button', name='Request daemon restart')).to_have_count(0)
                direct.close()
                page.reload()
                start.click()
                page.get_by_role('button', name='Cancel restart').click()
                supervisor.assert_not_called()
                start.click()
                page.get_by_role('button', name='Confirm daemon restart').click()
                expect(page.get_by_text('Restart request accepted. Completion is not confirmed.')).to_be_visible()
                supervisor.assert_called_once_with(profile.resolve())

    @skipUnless(os.environ.get('EVOLIS_TEST_BROWSER') == '1', 'set EVOLIS_TEST_BROWSER=1')
    def test_multica_resource_discovery_and_import(self):
        from playwright.sync_api import expect, sync_playwright

        fixture = runtime.CombinedDashboardTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        profile = fixture.root / 'profiles' / 'evolis'
        site = fixture.browser_site(profile, True)
        registry = profile / 'evolis/projects.json'
        registry.parent.mkdir(parents=True, exist_ok=True)
        link = project_fixtures.LINK
        same_workspace = {**link, 'project_id': '55555555-5555-4555-8555-555555555555'}
        other_workspace = {**link, 'workspace_id': '66666666-6666-4666-8666-666666666666'}
        registry.write_text(json.dumps({'projects': {
            'sample': {**project_fixtures.ENTRY, 'multica': [link, same_workspace]},
            'ambiguous': {**project_fixtures.ENTRY, 'multica': [other_workspace, {**link, 'connection': 'other'}]},
        }}), encoding='utf-8')
        before = registry.read_bytes()
        workspace = project_fixtures.LINK['workspace_id']
        agent = '33333333-3333-4333-8333-333333333333'
        module = 'evolis.surfaces.dashboard.dashboard_projects'
        with (patch(f'{module}.list_workspaces', return_value=(project_fixtures.WorkspaceSummary(workspace, 'qa', 'QA'),)),
              patch(f'{module}.list_agents', return_value=(
                  project_fixtures.AgentSummary(agent, workspace, 'private-label', None, 'online', 'linux'),)) as agents,
              patch(f'{module}.list_runtimes', return_value=()),
              patch.object(dashboard_react, 'BUNDLE_ROOT', runtime.fixtures.PACKAGED_BUNDLE),
              sync_playwright() as playwright, playwright.chromium.launch() as browser):
            page = browser.new_page()
            page.set_default_timeout(5000)
            page.context.add_cookies([{'name': 'operator', 'value': 'fixture', 'url': site}])
            page.goto(site + '/p/default/next/projects')
            message = 'Resource discovery requires exactly one configured Multica workspace.'
            expect(page.get_by_text(message)).to_be_visible()
            discover = page.get_by_role('button', name='Discover Multica resources')
            expect(discover).to_have_count(1)
            discover.click()
            expect(page.get_by_text('Resource IDs: 1 agents, 0 runtimes')).to_be_visible()
            self.assertEqual(registry.read_bytes(), before)
            page.get_by_role('button', name='Refresh and import resource IDs').click()
            expect(page.get_by_text('Multica resource IDs imported.')).to_be_visible()
            self.assertEqual(agents.call_count, 2)
            agents.assert_called_with(profile, 'qa', workspace)
            self.assertEqual(json.loads(registry.read_bytes())['projects']['sample']['multica_inventory'], {
                'connection': 'qa', 'workspace_id': workspace, 'agent_ids': [agent], 'runtime_ids': [],
            })
            self.assertNotIn(b'private-label', registry.read_bytes())
            page.close()

    @skipUnless(os.environ.get('EVOLIS_TEST_BROWSER') == '1', 'set EVOLIS_TEST_BROWSER=1')
    def test_operator_can_create_edit_and_delete_project(self):
        from playwright.sync_api import expect, sync_playwright

        fixture = runtime.CombinedDashboardTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        root = fixture.root / 'profiles' / 'evolis'
        site = fixture.browser_site(root, True)
        endpoint = '/api/v1/profiles/default/projects/editor'
        self.assertEqual(fixture.get(endpoint.replace('/default/', '/evolis/'))[0], 403)
        with (patch.object(dashboard_react, 'BUNDLE_ROOT', runtime.fixtures.PACKAGED_BUNDLE),
              sync_playwright() as playwright, playwright.chromium.launch() as browser):
            page = browser.new_page()
            page.set_default_timeout(5000)
            page.context.add_cookies([{'name': 'operator', 'value': 'fixture', 'url': site}])
            page.goto(site + '/p/default/next/projects')
            with page.expect_response(lambda response: response.url == site + endpoint) as response:
                page.get_by_role('button', name='Prepare new project').click()
            revision = response.value.json()['revision']
            entry = json.dumps({'repositories': {'main': 'fixture/created'}})
            payload = {'project': 'project-test', 'action': 'create', 'revision': revision, 'entry': entry}
            headers = {'Origin': site.removesuffix(runtime.MOUNT), 'Cookie': 'operator=fixture'}
            self.assertEqual(runtime.post_json(site + endpoint, payload, headers)[0], 403)
            csrf = page.locator('meta[name="evolis-csrf"]').get_attribute('content')
            headers['X-Evolis-CSRF'] = csrf
            self.assertEqual(runtime.post_json(site + endpoint, payload, {**headers, 'Origin': 'https://other.test'})[0], 403)
            self.assertFalse((root / 'evolis/projects.json').exists())
            page.get_by_label('Project ID').fill('project-test')
            page.get_by_label('Project JSON').fill(entry)
            page.get_by_role('button', name='Save project').click()
            card = page.get_by_role('article').filter(has=page.get_by_role('heading', name='project-test', exact=True))
            expect(card.get_by_text('fixture/created', exact=True)).to_be_visible()
            self.assertEqual(runtime.post_json(site + endpoint, payload, headers)[0], 409)
            self.edit_and_delete_project(expect, card)
            self.assertEqual(json.loads((root / 'evolis/projects.json').read_text())['projects'], {})
            page.close()

    def edit_and_delete_project(self, expect, card):
        edit = card.get_by_role('button', name='Edit project-test')
        edit.click()
        entry = card.get_by_label('Project JSON')
        expect(entry).to_contain_text('fixture/created')
        entry.fill('{"repositories":{"main":"fixture/updated"}}')
        card.get_by_role('button', name='Save project').click()
        expect(card.get_by_text('fixture/updated', exact=True)).to_be_visible()
        edit.click()
        delete = card.get_by_role('button', name='Delete project')
        expect(delete).to_be_disabled()
        card.get_by_label('Confirm deletion').check()
        delete.click()
        expect(card).to_have_count(0)

    @skipUnless(os.environ.get('EVOLIS_TEST_BROWSER') == '1', 'set EVOLIS_TEST_BROWSER=1')
    def test_asset_upgrade_requires_an_operator_and_a_current_preview(self):
        from playwright.sync_api import expect, sync_playwright

        fixture = runtime.CombinedDashboardTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        profile = fixture.root / 'profiles' / 'evolis'
        (profile / OWNER_FILE).write_bytes(OWNER)
        manager = AssetManager(profile)
        site = fixture.browser_site(profile, True)
        path = '/api/v1/profiles/default/assets/workflow/math-paper/upgrade'
        self.assertEqual(fixture.get(path.replace('/default/', '/evolis/'))[0], 403)
        headers = {'Origin': site.removesuffix(runtime.MOUNT), 'Cookie': 'operator=fixture'}
        with (patch.object(dashboard_react, 'BUNDLE_ROOT', runtime.fixtures.PACKAGED_BUNDLE),
              sync_playwright() as playwright, playwright.chromium.launch() as browser):
            page = browser.new_page()
            page.set_default_timeout(5000)
            page.context.add_cookies([{'name': 'operator', 'value': 'fixture', 'url': site}])
            page.goto(site + '/p/default/system')
            row = page.get_by_role('row').filter(has=page.get_by_role('rowheader', name='math-paper'))
            preview = row.get_by_role('button', name='Preview install or upgrade')
            with page.expect_response(lambda response: response.url == site + path) as response:
                preview.click()
            plan = response.value.json()
            expect(row.get_by_role('list', name='Planned asset changes')).to_contain_text('math-paper')
            self.assertFalse(manager.manifest.exists())
            payload = {'revision': plan['revision'], 'confirm': 'apply'}
            self.assertEqual(runtime.post_json(site + path, payload, headers)[0], 403)
            self.assertFalse(manager.manifest.exists())
            row.get_by_role('button', name='Apply previewed changes').click()
            expect(row.get_by_text('Workflow assets updated.')).to_be_visible()
            self.assertTrue(manager.manifest.is_file())
            saved = manager.manifest.read_bytes()
            csrf = page.locator('meta[name="evolis-csrf"]').get_attribute('content')
            self.assertEqual(runtime.post_json(site + path, payload, {**headers, 'X-Evolis-CSRF': csrf})[0], 409)
            self.assertEqual(manager.manifest.read_bytes(), saved)
            page.close()

    def test_asset_inventory_reads_profile_state_without_installing(self):
        fixture = runtime.CombinedDashboardTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        profile = fixture.root / 'profiles' / 'evolis'
        manager = AssetManager(profile)
        path = '/api/v1/profiles/evolis/assets'

        def workflow(url):
            status, _, body = fixture.get(url)
            self.assertEqual(status, 200)
            return next(row for row in json.loads(body)['items']
                        if row['kind'] == 'workflow' and row['name'] == 'math-paper')

        self.assertEqual(workflow(path)['state'], 'available')
        self.assertFalse(manager.manifest.exists())
        manager.mutate('add', 'math-paper')
        published = manager.manifest.read_bytes()
        self.assertEqual(workflow(path)['state'], 'installed')
        code, _, body = fixture.get(path + '/workflow/demo')
        self.assertEqual((code, json.loads(body)), (200, {'title': None, 'nodes': [
            {'id': 'A', 'task': 'card', 'depends_on': []},
        ]}))
        code, _, body = fixture.get(path + '/task/card')
        self.assertEqual((code, json.loads(body)), (200, {'title': 'Inspect fixture', 'nodes': []}))
        self.assertEqual(fixture.get(path.replace('/evolis/', '/default/') + '/task/card')[0], 404)
        self.assertEqual(fixture.get(path + '/plugin/evolis')[0], 400)
        self.assertEqual(workflow(path.replace('/evolis/', '/default/'))['state'], 'available')
        self.assertEqual(manager.manifest.read_bytes(), published)

    def test_integrations_read_only_summary_is_profile_scoped(self):
        fixture = runtime.CombinedDashboardTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        profile = fixture.root / 'profiles' / 'evolis'
        save_config(profile, {'enabled': True, 'default_connection': 'sample', 'connections': {'sample': {
            'label': 'Sample', 'server_url': 'https://tracker.example.test',
            'auth': {'type': 'cli_profile', 'cli_profile': 'private-fixture-profile'},
            'workspace_policy': 'allowlist', 'allowed_workspace_ids': [],
        }}})
        url = '/api/v1/profiles/evolis/integrations'
        with patch('subprocess.run', side_effect=AssertionError('Integration GET contacted a provider')):
            status, _, body = fixture.get(url)
            self.assertEqual((status, json.loads(body)), (200, {
                'enabled': True, 'default_connection': 'sample', 'connection_count': 1,
            }))
            status, _, body = fixture.get(url.replace('/evolis/', '/default/'))
            self.assertEqual((status, json.loads(body)), (200, {
                'enabled': False, 'default_connection': None, 'connection_count': 0,
            }))

    def project_fixture(self, fixture):
        path = fixture.root / 'profiles' / 'evolis' / 'evolis' / 'projects.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'default_project': 'sample', 'projects': {'sample': {
            'repositories': {'main': 'sample/repo'}, 'workflow_configs': {'demo': {}},
        }}}), encoding='utf-8')

    def test_projects_are_profile_scoped_and_invalid_config_is_contained(self):
        fixture = runtime.CombinedDashboardTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.project_fixture(fixture)
        url = '/api/v1/profiles/evolis/projects'
        status, _, body = fixture.get(url)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {'default_project': 'sample', 'items': [{
            'project_id': 'sample', 'repositories': {'main': 'sample/repo'},
            'workflow_configs': ['demo'], 'tracker_routes': 0, 'tracker_workspaces': 0,
        }]})
        self.assertEqual(json.loads(fixture.get(url.replace('/evolis/', '/default/'))[2])['items'], [])
        path = fixture.root / 'profiles' / 'evolis' / 'evolis' / 'projects.json'
        path.write_text('private-malformed-registry', encoding='utf-8')
        status, _, body = fixture.get(url)
        self.assertEqual(status, 503)
        self.assertNotIn(b'private-malformed-registry', body)

    def test_hook_post_remains_compatible_and_system_only_exposes_receipt_count(self):
        fixture = runtime.CombinedDashboardTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        path = '/api/v1/profiles/evolis/system'
        empty = json.loads(fixture.get(path)[2])
        self.assertEqual(empty['hook_events_buffered'], 0)
        self.assertIsNone(empty['hook_last_received_at'])
        self.assertIsNone(empty['hook_last_body_bytes'])
        connection = fixture.connection()
        payload = 'body-fixture ✓'.encode()
        connection.request('POST', '/events?marker=query-fixture', payload)
        with connection.getresponse() as response:
            self.assertEqual((response.status, response.read()), (201, b'Event recorded.\n'))
        status, _, body = fixture.get(path)
        self.assertEqual(status, 200)
        receipt = json.loads(body)
        self.assertEqual(receipt['hook_events_buffered'], 1)
        self.assertEqual(receipt['hook_last_body_bytes'], len(payload))
        self.assertTrue(receipt['hook_last_received_at'].endswith('Z'))
        other = json.loads(fixture.get(path.replace('/evolis/', '/default/'))[2])
        self.assertEqual(other['hook_last_received_at'], receipt['hook_last_received_at'])
        self.assertNotIn(b'query-fixture', body)
        self.assertNotIn(b'body-fixture', body)

    @skipUnless(os.environ.get('EVOLIS_TEST_BROWSER') == '1', 'set EVOLIS_TEST_BROWSER=1')
    def test_run_layout_profile_switch_and_evidence_preview(self):
        from playwright.sync_api import expect, sync_playwright

        fixture = runtime.CombinedDashboardTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.record_task_fixture(b'<b>fixture evidence content</b>')
        store = SessionBinding(fixture.root / 'profiles' / 'evolis').store
        run = store.read(fixture.run_id)
        title = 'DEMO-12: Dashboard API and interface parity'
        store.commit(fixture.run_id, expected_revision=run['revision'], task_states={}, summary=title,
                     decision={'kind': 'fixture_summary'})
        self.project_fixture(fixture)
        hook_payload = b'layout-hook-fixture'
        connection = fixture.connection()
        connection.request('POST', '/events?marker=layout-query-fixture', hook_payload)
        with connection.getresponse() as receipt:
            self.assertEqual((receipt.status, receipt.read()), (201, b'Event recorded.\n'))
        with ExitStack() as stack:
            stack.enter_context(patch.object(dashboard_react, 'BUNDLE_ROOT', runtime.fixtures.PACKAGED_BUNDLE))
            browser = stack.enter_context(sync_playwright()).chromium.launch()
            stack.callback(browser.close)
            for width, height in ((1440, 900), (1280, 800), (390, 844)):
                with self.subTest(viewport=(width, height)):
                    page = browser.new_page(viewport={'width': width, 'height': height})
                    page.set_default_timeout(5000)
                    page.goto(fixture.server.url + '/p/evolis/runs')
                    expect(page.get_by_role('link', name=title, exact=True)).to_be_visible()
                    capture_layout(page, f'runs-light-{width}x{height}')
                    theme = page.get_by_role('combobox', name='Theme', exact=True)
                    page.emulate_media(color_scheme='dark')
                    expect(page.locator('html')).to_have_css('color-scheme', 'dark')
                    theme.select_option('light')
                    expect(page.locator('html')).to_have_css('color-scheme', 'light')
                    theme.select_option('dark')
                    page.emulate_media(color_scheme='light')
                    expect(page.locator('html')).to_have_css('color-scheme', 'dark')
                    expect(page.locator('body')).to_have_css('background-color', 'rgb(15, 23, 42)')
                    self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))
                    capture_layout(page, f'runs-dark-{width}x{height}')
                    nav = page.get_by_role('navigation', name='Dashboard', exact=True)
                    self.assertEqual(nav.get_by_role('link', name='Runs', exact=True).evaluate(
                        '(element) => getComputedStyle(element).textDecorationLine'), 'none')
                    nav.get_by_role('link', name='Projects', exact=True).click()
                    expect(page.get_by_role('heading', name='sample', exact=True)).to_be_visible()
                    expect(page.get_by_text('sample/repo', exact=True)).to_be_visible()
                    with page.expect_response('**/p/evolis/projects') as legacy:
                        page.get_by_role('link', name='Open legacy project management').click()
                    self.assertEqual(legacy.value.status, 200)
                    page.goto(fixture.server.url + '/p/evolis/runs')
                    page.get_by_role('combobox', name='Profile', exact=True).select_option('default')
                    expect(page).to_have_url(fixture.server.url + '/p/default/runs')
                    expect(theme).to_have_value('dark')
                    expect(page.get_by_text('No runs match these filters.')).to_be_visible()
                    page.get_by_role('link', name='System', exact=True).click()
                    hooks = page.get_by_role('region', name='Hook diagnostics', exact=True)
                    expect(hooks).to_contain_text(f'{len(hook_payload)} body bytes')
                    expect(hooks.locator('time')).to_be_visible()
                    expect(hooks).not_to_contain_text(hook_payload.decode())
                    expect(hooks).not_to_contain_text('layout-query-fixture')
                    expect(page.get_by_role('table', name='Asset versions').get_by_role(
                        'rowheader', name='math-paper', exact=True)).to_have_count(1)
                    expect(page.get_by_role('region', name='Integrations').get_by_text('Multica: Disabled',
                                                                                    exact=False)).to_be_visible()
                    page.goto(fixture.server.url + f'/p/evolis/runs/{fixture.run_id}')
                    expect(page.get_by_role('heading', name=title, exact=True)).to_be_visible()
                    page.get_by_text(f'Run ID {fixture.run_id[:8]}', exact=True).click()
                    expect(page.get_by_text(fixture.run_id, exact=True)).to_be_visible()
                    page.get_by_text(f'Run ID {fixture.run_id[:8]}', exact=True).click()
                    page.get_by_text('Task details and evidence', exact=True).click()
                    page.get_by_role('button', name='Preview report', exact=True).click()
                    expect(page.get_by_text('<b>fixture evidence content</b>', exact=True)).to_be_visible()
                    self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))
                    capture_layout(page, f'trace-dark-{width}x{height}')
                    page.close()
