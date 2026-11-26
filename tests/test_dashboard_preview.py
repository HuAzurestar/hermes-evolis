import tempfile
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen

from test_dashboard_runs import serving
from evolis.dashboard_runs import RunViews
from evolis.query import QueryNotFound

HOME = '/platform-preview'
WORKFLOWS = HOME + '/workflows'
CARDS = WORKFLOWS + '/tasks'


class PreviewTests(unittest.TestCase):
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
