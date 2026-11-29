"""Exercise project management through the real loopback Dashboard server."""

from contextlib import ExitStack
from html.parser import HTMLParser
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit

from evolis.project_context import PROJECTS, load_projects, project_route
from evolis.project_discovery import AgentSummary, RuntimeHostSummary, WorkspaceSummary
from test_dashboard_runs import serving


ROUTE = '/p/evolis/projects'
OTHER = '/p/delivery/projects'
LINK = {'connection': 'qa', 'workspace_id': '11111111-1111-4111-8111-111111111111',
        'project_id': '22222222-2222-4222-8222-222222222222'}
ENTRY = {'repositories': {'app': 'team/app'}, 'defaults': {'repositories': 'app'},
         'multica': [LINK], 'workflow_configs': {'review': {'hosts': 'qa'}}}


class FormReader(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.forms = []
        self.current = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'form':
            self.current = {}
            self.forms.append((attrs, self.current))
        elif tag == 'input' and self.current is not None and attrs.get('type') == 'hidden':
            self.current[attrs['name']] = attrs['value']

    def handle_endtag(self, tag):
        if tag == 'form':
            self.current = None


class DashboardProjectTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        base = Path(stack.enter_context(TemporaryDirectory())).resolve()
        self.root = base / 'profiles/evolis'
        self.other = base / 'profiles/delivery'
        for root in (self.root, self.other):
            root.mkdir(parents=True)
            (root / 'config.yaml').touch()
        self.path = self.root / PROJECTS
        self.url = stack.enter_context(serving(data_root=base, initial_profile='evolis'))

    def request(self, path=ROUTE, body=None, headers=None, *, url=None):
        target = urlsplit(url or self.url)
        assert target.hostname is not None
        conn = HTTPConnection(target.hostname, target.port, timeout=5)
        try:
            conn.request('GET' if body is None else 'POST', path, body, headers or {})
            response = conn.getresponse()
            return response.status, response.read().decode('utf-8')
        finally:
            conn.close()

    def form(self, action='create', *, path=ROUTE, url=None):
        status, page = self.request(path, url=url)
        self.assertEqual(status, 200)
        for attrs, fields in FormReader(page).forms:
            if fields.get('action') == action:
                self.assertEqual(attrs, {'method': 'post', 'action': path})
                return fields
        self.fail(f'Missing form: {action}')

    def post(self, fields, *, path=ROUTE, headers=None, url=None, suffix=''):
        defaults = {'Origin': url or self.url, 'Content-Type': 'application/x-www-form-urlencoded',
                    'Sec-Fetch-Site': 'same-origin'}
        if headers is not None:
            defaults.update(headers)
        return self.request(path, urlencode(fields) + suffix, defaults, url=url)

    def create(self, **overrides):
        return self.post({**self.form(), 'project': 'alpha', 'entry': json.dumps(ENTRY), **overrides})

    def test_hierarchy_displays_effective_references_and_sources(self):
        entry = {
            'repositories': {'app': 'team/app', 'docs': 'team/docs'},
            'defaults': {'repositories': 'app', 'hosts': 'project-host'},
            'workflow_configs': {'review': {'hosts': 'review-host'}, 'write': {'repositories': 'docs'}},
        }
        self.path.parent.mkdir()
        self.path.write_text(json.dumps({'global': {'trackers': 'tracker-ref', 'hosts': 'default-host'},
                                         'projects': {'alpha': entry}}))
        raw = self.path.read_bytes()
        status, page = self.request()
        self.assertEqual(status, 200)
        self.assertIn('Global → Project → workflow_configs → Run', page)
        self.assertIn('实际仓库以启动时授权的选择为准', page)
        self.assertIn('Run 在创建时冻结', page)
        project_default, review, write = [p.split('</table>', 1)[0] for p in page.split('<caption>')[1:]]
        self.assertIn('项目默认值', project_default)
        self.assertIn('<code>project-host</code></td><td>Project</td>', project_default)
        self.assertIn('<code>app</code> → <code>team/app</code></td><td>Project</td>', project_default)
        self.assertIn('<code>review</code>', review)
        self.assertIn('<code>review-host</code></td><td>workflow_configs</td>', review)
        self.assertIn('<code>tracker-ref</code></td><td>Global</td>', review)
        self.assertIn('<td>—</td><td>未设置</td>', review)
        self.assertIn('<code>write</code>', write)
        self.assertIn('<code>docs</code> → <code>team/docs</code></td><td>workflow_configs</td>', write)
        self.assertIn('<code>project-host</code></td><td>Project</td>', write)
        self.assertEqual(self.path.read_bytes(), raw)

    def test_scoped_nav_and_crud_preserve_other_profile_and_global_defaults(self):
        self.path.parent.mkdir()
        self.path.write_text('{"global":{"hosts":"default"},"projects":{}}', encoding='utf-8')
        other_path = self.other / PROJECTS
        other_path.parent.mkdir()
        other_path.write_text('{"projects":{"other":{"repositories":{"main":"team/other"}}}}', encoding='utf-8')
        other_bytes = other_path.read_bytes()
        self.assertIn(f'href="{ROUTE}"', self.request('/p/evolis/platform-preview')[1])
        status, page = self.request('/projects')
        self.assertEqual(status, 200)
        self.assertIn(f'href="{ROUTE}" aria-current="page"', page)
        self.assertIn(f'href="{OTHER}"', page)
        self.assertIn('尚未注册项目', page)

        status, page = self.create()
        self.assertEqual(status, 200)
        self.assertIn('<h3>alpha</h3>', page)
        registry = load_projects(self.root)
        self.assertEqual(registry[:2], ({'hosts': 'default'}, {'alpha': ENTRY}))
        self.assertEqual(project_route(registry, LINK), 'alpha')

        edited = {**ENTRY, 'repositories': {'app': 'team/renamed'}}
        status, page = self.post({**self.form('update'), 'entry': json.dumps(edited)})
        self.assertEqual(status, 200)
        self.assertIn('team/renamed', page)
        self.assertEqual(load_projects(self.root)[1], {'alpha': edited})
        self.assertEqual(self.post({**self.form('delete'), 'confirm': '1'})[0], 200)
        self.assertEqual(load_projects(self.root), ({'hosts': 'default'}, {}, {}))
        self.assertEqual(other_path.read_bytes(), other_bytes)

    def test_request_guards_reject_without_writing(self):
        fields = {**self.form(), 'project': 'alpha', 'entry': json.dumps(ENTRY)}
        for headers, expected in [({'Host': 'localhost'}, 403), ({'Origin': 'https://other.invalid'}, 403),
                                  ({'Sec-Fetch-Site': 'same-site'}, 403), ({'Origin': 'null'}, 403),
                                  ({'Content-Type': 'application/json'}, 400),
                                  ({'Authorization': 'Bearer fixture'}, 400)]:
            with self.subTest(headers=headers):
                self.assertEqual(self.post(fields, headers=headers)[0], expected)
        self.assertEqual(self.request(ROUTE, urlencode(fields), {
            'Content-Type': 'application/x-www-form-urlencoded'})[0], 403)
        self.assertEqual(self.request(headers={'Sec-Fetch-Site': 'cross-site'})[0], 403)
        self.assertEqual(self.post({**fields, 'token': 'invalid'})[0], 403)
        self.assertEqual(self.post(fields, path='/projects')[0], 404)
        self.assertEqual(self.post(fields, path='/p/missing/projects')[0], 404)
        self.assertEqual(self.post(fields, path=ROUTE + '?x=1')[0], 400)
        self.assertEqual(self.post(fields, suffix='&project=duplicate')[0], 400)
        self.assertEqual(self.post(fields, suffix='&unexpected=1')[0], 400)
        self.assertEqual(self.post({**fields, 'entry': 'a' * 65536})[0], 413)
        self.assertEqual(self.post(fields, path=OTHER)[0], 409)
        self.assertFalse(self.path.exists())
        self.assertFalse((self.other / PROJECTS).exists())

    def test_rejected_edits_leave_registry_unchanged_and_do_not_echo_input(self):
        self.assertEqual(self.create()[0], 200)
        original = self.path.read_bytes()
        secret = 'fixture-unexpected-value'
        for entry in ('{', '{"repositories":{},"repositories":{"app":"team/app"}}',
                      json.dumps({**ENTRY, 'token': secret}),
                      json.dumps({**ENTRY, 'defaults': {'repositories': 'missing'}}),
                      json.dumps(ENTRY)):  # Duplicate Multica route in a different project.
            with self.subTest(entry=entry):
                status, page = self.create(project='beta', entry=entry)
                self.assertEqual(status, 400)
                self.assertNotIn(secret, page)
                self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self.create()[0], 409)
        self.assertEqual(self.post({**self.form('delete'), 'confirm': '0'})[0], 400)
        self.assertEqual(self.path.read_bytes(), original)

    def test_stale_edit_and_delete_do_not_overwrite_out_of_band_changes(self):
        self.assertEqual(self.create()[0], 200)
        edit, delete = self.form('update'), self.form('delete')
        later = (json.dumps({'projects': {'alpha': {**ENTRY, 'repositories': {'app': 'team/new'}}}})
                 + '\n').encode()
        self.path.write_bytes(later)
        self.assertEqual(self.post({**edit, 'entry': json.dumps(ENTRY)})[0], 409)
        self.assertEqual(self.post({**delete, 'confirm': '1'})[0], 409)
        self.assertEqual(self.path.read_bytes(), later)

    def test_unreadable_registry_is_not_rendered_or_overwritten(self):
        fields = {**self.form(), 'project': 'alpha', 'entry': json.dumps(ENTRY)}
        self.path.parent.mkdir()
        raw = b'{"projects":{},"credential":"fixture-do-not-render"}'
        self.path.write_bytes(raw)
        for status, page in (self.request(), self.post(fields)):
            self.assertGreaterEqual(status, 400)
            self.assertNotIn('fixture-do-not-render', page)
            self.assertNotIn('<textarea', page)
        self.assertEqual(self.path.read_bytes(), raw)

    def test_linked_registry_is_not_read_or_replaced(self):
        fields = {**self.form(), 'project': 'alpha', 'entry': json.dumps(ENTRY)}
        self.path.parent.mkdir()
        target = self.other / 'outside.json'
        raw = b'{"projects":{"outside":{"repositories":{"app":"team/outside"}}}}'
        target.write_bytes(raw)
        try:
            self.path.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest('Symlinks unavailable')
        status, page = self.request()
        self.assertEqual(status, 500)
        self.assertNotIn('team/outside', page)
        self.assertGreaterEqual(self.post(fields)[0], 400)
        self.assertTrue(self.path.is_symlink())
        self.assertEqual(target.read_bytes(), raw)

    def test_preview_disables_projects_and_single_profile_supports_it(self):
        with serving(self.root, platform_preview=True, preview_roots=[self.other]) as url:
            self.assertNotIn('/projects', self.request('/platform-preview', url=url)[1])
            for route in ('/projects', ROUTE):
                self.assertEqual(self.request(route, url=url)[0], 404)
                self.assertEqual(self.post({}, path=route, url=url)[0], 404)
        with serving(self.root) as url:
            self.assertIn('href="/projects"', self.request('/runs', url=url)[1])
            fields = {**self.form(path='/projects', url=url), 'project': 'local', 'entry': json.dumps(ENTRY)}
            self.assertEqual(self.post(fields, path='/projects', url=url)[0], 200)
        self.assertEqual(load_projects(self.root)[1], {'local': ENTRY})

    def test_discovery_reads_only_the_saved_workspace_and_escapes_labels(self):
        self.assertEqual(self.create()[0], 200)
        fields = self.form('discover')
        original = self.path.read_bytes()
        workspace = LINK['workspace_id']
        module = 'evolis.dashboard_projects'
        with patch(f'{module}.list_workspaces', return_value=(
                WorkspaceSummary(workspace, 'qa', 'QA Workspace'),
                WorkspaceSummary('other', 'other', 'other-workspace-marker'))) as workspaces, \
             patch(f'{module}.list_agents', return_value=(
                 AgentSummary('agent-id', workspace, '<script>label</script>', None, 'online', 'linux'),)) as agents, \
             patch(f'{module}.list_runtimes', return_value=(
                 RuntimeHostSummary('host-id', workspace, 'Fixture Host', 'online', 'linux'),)) as hosts:
            self.assertEqual(self.post({**fields, 'token': 'invalid'})[0], 403)
            self.assertEqual(self.post({**fields, 'revision': 'stale'})[0], 409)
            status, page = self.post(fields)
        self.assertEqual(status, 200)
        self.assertIn('Fixture Host', page)
        self.assertIn('Multica 实时状态（本次查询）', page)
        self.assertIn('尚未导入资源 ID。', page)
        self.assertIn('&lt;script&gt;label&lt;/script&gt;', page)
        self.assertNotIn('other-workspace-marker', page)
        workspaces.assert_called_once_with(self.root, 'qa')
        agents.assert_called_once_with(self.root, 'qa', workspace)
        hosts.assert_called_once_with(self.root, 'qa', workspace)
        self.assertEqual(self.path.read_bytes(), original)

    def test_import_saves_ids_only_and_refuses_a_stale_form(self):
        self.assertEqual(self.create()[0], 200)
        fields = self.form('import')
        workspace = LINK['workspace_id']
        agent = '33333333-3333-4333-8333-333333333333'
        host = '44444444-4444-4444-8444-444444444444'
        module = 'evolis.dashboard_projects'
        with patch(f'{module}.list_workspaces', return_value=(WorkspaceSummary(workspace, 'qa', 'QA'),)), \
             patch(f'{module}.list_agents', return_value=(
                 AgentSummary(agent, workspace, 'not-persisted', None, 'online', 'linux'),)), \
             patch(f'{module}.list_runtimes', return_value=(
                 RuntimeHostSummary(host, workspace, 'not-persisted', 'online', 'linux'),)):
            self.assertEqual(self.post({**fields, 'token': 'invalid'})[0], 403)
            status, page = self.post(fields)
            self.assertEqual(status, 200)
            self.assertIn('Multica 实时状态（本次查询）', page)
            self.assertIn('已保存 Multica 资源 ID；未授予新权限。', page)
            self.assertEqual(self.post(fields)[0], 409)
        self.assertEqual(load_projects(self.root)[1]['alpha']['multica_inventory'], {
            'connection': 'qa', 'workspace_id': workspace, 'agent_ids': [agent], 'runtime_ids': [host],
        })
        self.assertNotIn('not-persisted', self.path.read_text())
        status, page = self.request()
        self.assertEqual(status, 200)
        self.assertIn('已保存的资源清单（仅 ID）', page)
        self.assertIn(f'Agent ID：<code>{agent}</code>', page)
        self.assertIn(f'Runtime ID：<code>{host}</code>', page)
        self.assertNotIn('not-persisted', page)
        self.assertNotIn('Multica 实时状态（本次查询）', page)
        saved = self.path.read_bytes()
        with patch(f'{module}.list_workspaces', return_value=(WorkspaceSummary(workspace, 'qa', 'QA'),)), \
             patch(f'{module}.list_agents', return_value=()), \
             patch(f'{module}.list_runtimes', return_value=(
                 RuntimeHostSummary(host, workspace, 'Live Host', 'offline', 'linux'),)):
            status, page = self.post(self.form('discover'))
        self.assertEqual(status, 200)
        inventory, live = page.split('<h5>Multica 实时状态（本次查询）</h5>', 1)
        self.assertIn(f'Agent ID：<code>{agent}</code>', inventory)
        self.assertNotIn('Live Host', inventory)
        self.assertIn('Agent：无', live)
        self.assertIn('<td>offline</td>', live)
        self.assertEqual(self.path.read_bytes(), saved)

    def test_discovery_controls_require_exactly_one_workspace(self):
        branch = {**LINK, 'project_id': '55555555-5555-4555-8555-555555555555'}
        multi = {**ENTRY, 'multica': [branch, {**LINK, 'workspace_id': '33333333-3333-4333-8333-333333333333'}]}
        no_route = {**ENTRY, 'multica': []}
        self.assertEqual(self.create()[0], 200)
        self.assertEqual(self.create(project='beta', entry=json.dumps(multi))[0], 200)
        self.assertEqual(self.create(project='gamma', entry=json.dumps(no_route))[0], 200)
        status, page = self.request()
        self.assertEqual(status, 200)
        self.assertIn('刷新和导入仅适用于绑定到唯一 Multica 工作区的项目。', page)
        original = self.path.read_bytes()
        for action in ('discover', 'import'):
            forms = [fields for _, fields in FormReader(page).forms if fields.get('action') == action]
            self.assertEqual([fields['project'] for fields in forms], ['alpha'])
            with patch('evolis.dashboard_projects.list_workspaces') as workspaces:
                for project in ('beta', 'gamma'):
                    self.assertEqual(self.post({**forms[0], 'project': project})[0], 400)
                workspaces.assert_not_called()
        self.assertEqual(self.path.read_bytes(), original)

    def test_import_conflicts_if_registry_changes_during_provider_read(self):
        self.assertEqual(self.create()[0], 200)
        fields = self.form('import')
        workspace = LINK['workspace_id']
        updated = json.dumps({'projects': {'alpha': {**ENTRY, 'repositories': {'app': 'team/new'}}}}).encode()

        def provider_read(*_):
            self.path.write_bytes(updated)
            return ()

        module = 'evolis.dashboard_projects'
        with patch(f'{module}.list_workspaces', return_value=(WorkspaceSummary(workspace, 'qa', 'QA'),)), \
             patch(f'{module}.list_agents', side_effect=provider_read), \
             patch(f'{module}.list_runtimes', return_value=()):
            status, page = self.post(fields)
        self.assertEqual(status, 409)
        self.assertNotIn('Multica 实时状态（本次查询）', page)
        self.assertEqual(self.path.read_bytes(), updated)
