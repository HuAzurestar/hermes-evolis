import tempfile
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen

from test_dashboard_runs import serving
from evolis.dashboard_runs import RunViews
from evolis.profile import OWNER, OWNER_FILE, dashboard_profiles
from evolis.query import QueryNotFound
from evolis.run_store import RunStore
from evolis.workflow import CapabilityRegistry

HOME = '/platform-preview'
WORKFLOWS = HOME + '/workflows'
CARDS = WORKFLOWS + '/tasks'


class PreviewTests(unittest.TestCase):
    def test_profiles_are_url_scoped_and_not_a_server_wide_switch(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            primary, other, hidden = (base / name for name in ('primary', 'other', 'hidden'))
            for root in (primary, other, hidden):
                (root / 'task').mkdir(parents=True)
                (root / 'task/card.yaml').write_text(
                    f'title: {root.name} title\nguide: {root.name} guide\ntools: []\nacceptance: []\n', encoding='utf8')
            preview = RunViews(primary, platform_preview=True, preview_roots=[other])
            catalog = preview.render(HOME).decode()
            self.assertIn('<details class="profile-switch"><summary', catalog)
            self.assertIn('aria-current="true">✓ primary', catalog)
            self.assertNotIn('>Profiles</a>', catalog)
            self.assertEqual(preview.render(HOME + '/profiles'), preview.render(HOME))
            self.assertIn('href="/p/other/platform-preview"', catalog)
            self.assertNotIn('/p/hidden/', catalog)
            self.assertNotIn('>hidden</h2>', catalog)
            self.assertNotIn(str(base), catalog)
            target = '/p/other' + CARDS + '/card'
            other_page = preview.render(target).decode()
            self.assertIn('other guide', other_page)
            self.assertNotIn('primary guide', other_page)
            self.assertIn('href="/p/other/platform-preview/workflows/tasks"', other_page)
            self.assertIn('href="/p/primary/platform-preview/workflows/tasks"', other_page)
            self.assertIn(b'primary guide', preview.render(CARDS + '/card'))
            for path in ('/p/hidden' + HOME, '/p/%2e%2e' + HOME, '/p/other/runs',
                         '/p/other/p/primary' + HOME):
                with self.subTest(path=path), self.assertRaises(QueryNotFound):
                    preview.render(path)
            with self.assertRaises(QueryNotFound):
                RunViews(primary).render(target)
            with self.assertRaises(ValueError):
                RunViews(primary, platform_preview=True, preview_roots=[primary])

    def test_discovery_includes_empty_and_unmanaged_but_not_ghosts(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            profiles = base / 'profiles'
            for name in ('evolis', 'delivery', 'unrelated', 'default', 'ghost', 'removed'):
                root = profiles / name
                root.mkdir(parents=True)
                if name != 'ghost':
                    (root / ('SOUL.md' if name == 'unrelated' else 'config.yaml')).touch()
                if name == 'evolis':
                    (root / OWNER_FILE).write_bytes(OWNER)
            (profiles / '.deleted').mkdir()
            (profiles / '.deleted/removed').touch()
            self.assertEqual(dashboard_profiles(base), {'default': base, **{
                name: profiles / name for name in ('evolis', 'delivery', 'unrelated')}})

    def test_one_http_server_scopes_records_and_renders_real_empty_profiles(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            managed, delivery, other = (base / 'profiles' / name for name in
                                        ('evolis', 'evolisdeliverywin', 'unrelated'))
            runs = []
            for root in (managed, delivery):
                (root / 'workflow').mkdir(parents=True)
                (root / 'task').mkdir()
                (root / 'config.yaml').touch()
                (root / 'workflow/flow.yaml').write_text(
                    'schema: evolis.workflow/v1\nid: flow\ntasks: [{id: a, uses: card, rely: []}]\n', encoding='utf8')
                (root / 'task/card.yaml').write_text(
                    f'title: {root.name} card\nguide: Read only\ntools: []\nacceptance: []\n', encoding='utf8')
                runs.append(RunStore(root).create('flow', CapabilityRegistry({}, {}))['run_id'])
            (managed / OWNER_FILE).write_bytes(OWNER)
            other.mkdir()
            (other / 'SOUL.md').touch()
            before = {p: p.read_bytes() for p in base.rglob('*') if p.is_file()}
            with serving(data_root=base, initial_profile='evolisdeliverywin') as url:
                def get(path):
                    with urlopen(url + path, timeout=5) as response:
                        return response.read().decode('utf8')

                scope, run = '/p/evolisdeliverywin', runs[1]
                first = get('/')
                self.assertIn('切换 Profile，当前 evolisdeliverywin', first)
                self.assertIn(f'href="{scope}/runs/{run}"', first)
                self.assertNotIn(runs[0], first)
                self.assertIn('/p/default' + HOME, first)
                self.assertIn('/p/evolis' + HOME, first)
                self.assertIn('/p/unrelated' + HOME, first)
                for path, message in ((HOME, '还没有运行记录'), (WORKFLOWS, '还没有工作流定义'),
                                      (CARDS, '还没有任务卡')):
                    empty = get('/p/unrelated' + path)
                    self.assertIn(message, empty)
                    self.assertIn('切换 Profile，当前 unrelated', empty)
                    self.assertNotIn(run, empty)
                self.assertIn('切换 Profile，当前 default', get('/p/default' + HOME))
                self.assertIn(f'action="{scope}/runs"', get(scope + '/runs?q=' + run))
                self.assertIn('<h1>flow</h1>', get(scope + '/runs/' + run))
                self.assertIn('<h1>任务详情 · a</h1>', get(scope + '/runs/' + run + '/tasks/a'))
                self.assertIn('evolisdeliverywin card', get(scope + CARDS + '/card'))
                for path in ('/p/no-such' + HOME, '/p/%2e%2e' + HOME, '/p/unrelated/runs/' + run,
                             '/p/evolis/runs/' + run):
                    with self.subTest(path=path), self.assertRaises(HTTPError) as caught:
                        get(path)
                    self.assertEqual(caught.exception.code, 404)
                    caught.exception.close()
                self.assertEqual(get('/'), first)
                self.assertIn('Events (0)', get('/requests'))
            self.assertEqual({p: p.read_bytes() for p in base.rglob('*') if p.is_file()}, before)

    def test_opt_in_and_empty_states(self):
        with tempfile.TemporaryDirectory() as root:
            with serving(root) as default:
                with self.assertRaises(HTTPError) as caught:
                    urlopen(default + HOME, timeout=5)
                self.assertEqual(caught.exception.code, 404)
                caught.exception.close()
            preview = RunViews(root, platform_preview=True)
            for path, message in ((HOME, '还没有运行记录'), (WORKFLOWS, '还没有工作流定义'),
                                  (CARDS, '还没有任务卡')):
                self.assertIn(message.encode(), preview.render(path))
            self.assertFalse(list(Path(root).iterdir()))

    def test_workflow_steps_and_independent_card_catalog(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'workflow').mkdir()
            (root / 'task').mkdir()
            (root / 'workflow/flow.yaml').write_text('''schema: evolis.workflow/v1
id: flow
tasks: [{id: a, uses: shared, rely: [], prompt: '<em>goal</em>', hint: 'step only'},
        {id: b, uses: shared, rely: [a]}]
''', encoding='utf8')
            (root / 'workflow/another.yaml').write_text(
                'schema: evolis.workflow/v1\nid: another\ntasks: [{id: a, uses: shared, rely: []}]\n', encoding='utf8')
            fixture = '''title: {title}
guide: '<script>guide</script>'
tools: [{{ref: external-tool}}]
acceptance: []
checkout:
  success:
    evidence: {{report: file}}
'''
            for key, title in (('shared', 'Shared card'), ('standalone', 'Standalone card')):
                (root / f'task/{key}.yaml').write_text(fixture.format(title=title), encoding='utf8')
            (root / 'task/bad.yaml').write_text('title: []\n', encoding='utf8')
            preview = RunViews(root, platform_preview=True)
            before = {p: p.read_bytes() for p in root.rglob('*.yaml')}
            landing = preview.render(WORKFLOWS).decode()
            self.assertIn('<h1>another</h1>', landing)
            self.assertEqual(landing.count('<ol class="step-list">'), 1)
            workflow = preview.render(WORKFLOWS + '/flow').decode()
            self.assertIn('&lt;em&gt;goal&lt;/em&gt;', workflow)
            self.assertNotIn('<em>goal</em>', workflow)
            self.assertIn('step only', workflow)
            self.assertIn(CARDS + '/shared', workflow)
            self.assertIn('依赖步骤：<code>a</code>', preview.render(WORKFLOWS + '/flow').decode())
            shared = preview.render(CARDS + '/shared').decode()
            self.assertEqual(shared.count(f'href="{WORKFLOWS}/flow"'), 1)
            self.assertEqual(shared.count(f'href="{WORKFLOWS}/another"'), 1)
            self.assertIn(f'href="{CARDS}/shared" aria-current="page"', shared)
            catalog = preview.render(CARDS).decode()
            self.assertIn('Standalone card', catalog)
            self.assertIn('<h1>Shared card</h1>', catalog)
            self.assertNotIn('<h1>Standalone card</h1>', catalog)
            self.assertEqual(catalog.count('class="references"'), 1)
            self.assertIn('无法读取任务卡', catalog)
            card = preview.render(CARDS + '/standalone').decode()
            self.assertIn('&lt;script&gt;guide&lt;/script&gt;', card)
            self.assertNotIn('<script>', card)
            self.assertIn('external-tool', card)
            self.assertIn('report: file', card)
            self.assertNotIn('step only', card)
            self.assertIn('未被使用', card)
            with self.assertRaises(QueryNotFound):
                preview.render(CARDS + '/%2E%2E%2Fflow')
            self.assertEqual({p: p.read_bytes() for p in root.rglob('*.yaml')}, before)
            (root / 'workflow/broken.yaml').write_text('id: broken\n', encoding='utf8')
            partial = preview.render(CARDS + '/standalone').decode()
            self.assertIn('引用结果可能不完整', partial)
            self.assertNotIn('未被使用', partial)
