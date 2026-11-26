import tempfile
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen

from test_dashboard_runs import serving
from evolis.dashboard_runs import RunViews
from evolis.profile import OWNER, OWNER_FILE, managed_profile_roots
from evolis.query import QueryNotFound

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

    def test_discovery_finds_only_configured_managed_siblings(self):
        with tempfile.TemporaryDirectory() as temp:
            profiles = Path(temp).resolve() / 'profiles'
            for name in ('evolis', 'team', 'unmanaged', 'default', 'incomplete'):
                root = profiles / name
                root.mkdir(parents=True)
                if name != 'incomplete':
                    (root / 'config.yaml').write_text('{}\n', encoding='utf8')
                if name != 'unmanaged':
                    (root / OWNER_FILE).write_bytes(OWNER)
            self.assertEqual(managed_profile_roots(profiles / 'evolis'), (profiles / 'team',))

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
tasks: [{id: a, uses: shared, rely: [], prompt: '<em>goal</em>', hint: 'step only'}]
''', encoding='utf8')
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
            workflow = preview.render(WORKFLOWS).decode()
            self.assertIn('&lt;em&gt;goal&lt;/em&gt;', workflow)
            self.assertNotIn('<em>goal</em>', workflow)
            self.assertIn('step only', workflow)
            self.assertIn(CARDS + '/shared', workflow)
            catalog = preview.render(CARDS).decode()
            self.assertIn('Standalone card', catalog)
            self.assertEqual(catalog.count('>Shared card<'), 1)
            self.assertIn('无法读取任务卡', catalog)
            card = preview.render(CARDS + '/standalone').decode()
            self.assertIn('&lt;script&gt;guide&lt;/script&gt;', card)
            self.assertNotIn('<script>', card)
            self.assertIn('external-tool', card)
            self.assertIn('report: file', card)
            self.assertNotIn('step only', card)
            with self.assertRaises(QueryNotFound):
                preview.render(CARDS + '/%2E%2E%2Fflow')
            self.assertEqual({p: p.read_bytes() for p in root.rglob('*.yaml')}, before)
