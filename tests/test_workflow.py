from collections.abc import Callable
from dataclasses import FrozenInstanceError
from pathlib import Path
import tempfile
import unittest

from evolis.workflow import CapabilityRegistry, WorkflowLoadError, load_workflow


WORKFLOW = 'schema: evolis.workflow/v1\nid: change-review\ntasks:\n'
IMPLEMENT = '- {id: implement, uses: implement, rely: []}\n'
REVIEW = '- {id: first_review, uses: review, rely: [implement]}\n'
FINAL = '''- id: final_review
  uses: review
  rely: [first_review]
  prompt: 复核初审发现，明确指出哪些问题尚未解决。
  hint: 优先核对初审报告中引用的文件。
'''
CARD = '''title: 代码评审
guide: |
  读取变更后提交报告。
  没有发现也提交空列表。
tools:
  - ref: repo.read_diff
  - ref: review.submit
acceptance:
  - method: review.report_matches_diff
'''


def must_not_run(*args, **kwargs):
    raise AssertionError('loading must not invoke a capability')


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.profile = Path(directory.name)
        self.tools: dict[str, Callable] = {'repo.read_diff': must_not_run, 'review.submit': must_not_run}
        self.acceptance = {'review.report_matches_diff': must_not_run}
        self.registry = CapabilityRegistry(self.tools, self.acceptance)
        self.write('task/implement.yaml', 'title: 实现\nguide: 实现变更\ntools: []\nacceptance: []\n')
        self.write('task/review.yaml', CARD)

    def write(self, relative, contents):
        path = self.profile / relative
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(contents, encoding='utf-8')

    def load(self, text):
        self.write('workflow/change-review.yaml', text)
        return load_workflow(self.profile, 'change-review', self.registry)

    def rejects(self, text, *fragments):
        with self.assertRaises(WorkflowLoadError) as failure:
            self.load(text)
        for fragment in fragments:
            self.assertIn(fragment, str(failure.exception))

    def test_single_node_and_two_node_chain(self):
        self.assertEqual(self.load(WORKFLOW + IMPLEMENT).tasks[0].rely, ())
        two = self.load(WORKFLOW + REVIEW + IMPLEMENT)
        self.assertEqual([node.id for node in two.tasks], ['implement', 'first_review'])
        self.assertEqual(two.tasks[1].rely, ('implement',))

    def test_reused_card_and_node_specific_context(self):
        ordered = self.load(WORKFLOW + IMPLEMENT + REVIEW + FINAL)
        shuffled = self.load(WORKFLOW + FINAL + REVIEW + IMPLEMENT)
        self.assertEqual(shuffled, ordered)
        _, first, final = shuffled.tasks
        self.assertEqual((first.id, final.id), ('first_review', 'final_review'))
        self.assertIs(first.task, final.task)
        self.assertEqual(first.task.tools, ('repo.read_diff', 'review.submit'))
        self.assertEqual(final.task.acceptance, ('review.report_matches_diff',))
        for text in ('代码评审', '读取变更后提交报告。\n没有发现也提交空列表。'):
            self.assertIn(text, first.build_model_context())
            self.assertIn(text, final.build_model_context())
        for text in ('复核初审发现，明确指出哪些问题尚未解决。', '优先核对初审报告中引用的文件。'):
            self.assertIn(text, final.build_model_context())
            self.assertNotIn(text, first.build_model_context())
            self.assertNotIn(text, final.task.guide)
        self.assertNotIn('review.report_matches_diff', final.build_model_context())

    def test_template_is_read_only_and_loader_does_not_touch_providers_or_runs(self):
        self.write('providers/broken.py', 'raise AssertionError("provider was imported")\n')
        before = {p: p.read_bytes() for p in self.profile.rglob('*') if p.is_file()}
        workflow = self.load(WORKFLOW + IMPLEMENT + REVIEW)
        self.assertEqual({p: p.read_bytes() for p in self.profile.rglob('*')
                          if p.is_file() and p.parent.name != 'workflow'}, before)
        self.assertEqual({p.name for p in self.profile.iterdir()}, {'workflow', 'task', 'providers'})
        with self.assertRaises(FrozenInstanceError):
            setattr(workflow, 'id', 'renamed')
        with self.assertRaises(FrozenInstanceError):
            setattr(workflow.tasks[0], 'rely', ('changed',))
        with self.assertRaises(FrozenInstanceError):
            setattr(workflow.tasks[1].task, 'tools', ('repo.other',))

    def test_invalid_graphs(self):
        cases = (
            ('  []\n', ('tasks', '不能为空')),
            (IMPLEMENT + IMPLEMENT, ('节点 implement', 'tasks[1].id', '重名')),
            (REVIEW, ('节点 first_review', 'rely[0]', 'implement 不存在')),
            (IMPLEMENT.replace('[]', '[first_review]') + REVIEW,
             ('rely', '成环', 'implement', 'first_review')),
            (IMPLEMENT.replace('[]', '[implement]'), ('节点 implement', '成环')),
            (IMPLEMENT + REVIEW + FINAL.replace('[first_review]', '[implement]'),
             ('节点 implement', '分叉', 'first_review', 'final_review')),
            (IMPLEMENT + REVIEW + FINAL.replace('[first_review]', '[implement, first_review]'),
             ('节点 final_review', 'rely', '汇合')),
            (IMPLEMENT + REVIEW.replace('[implement]', '[]'), ('tasks', '多个起点', 'first_review')),
            (IMPLEMENT + REVIEW.replace('[implement]', '[implement, implement]'),
             ('节点 first_review', 'rely', '重复')),
            (IMPLEMENT.replace(', rely: []', '') + REVIEW, ('节点 implement', 'tasks[0].rely', '必填')),
        )
        for nodes, expected in cases:
            with self.subTest(nodes=nodes):
                self.rejects(WORKFLOW + nodes, 'change-review', *expected)

    def test_missing_card_and_wrong_capabilities(self):
        final = FINAL.replace('uses: review', 'uses: final-card')
        workflow = WORKFLOW + IMPLEMENT + REVIEW + final
        prefix = 'change-review → 节点 final_review → task/final-card.yaml → '
        self.rejects(workflow, prefix + 'uses：文件不存在')
        for old, new, field, reason in (
            ('review.submit', 'hermes.missing', 'tools[1].ref', '未注册'),
            ('review.submit', 'review.report_matches_diff', 'tools[1].ref', '类型不符'),
            ('review.report_matches_diff', 'review.submit', 'acceptance[0].method', '类型不符'),
            ('review.report_matches_diff', 'evolis.missing', 'acceptance[0].method', '未注册'),
        ):
            with self.subTest(ref=new):
                self.write('task/final-card.yaml', CARD.replace(old, new))
                self.rejects(workflow, prefix + f'{field}：{new} {reason}')
        self.write('task/final-card.yaml', CARD.replace('review.submit', 'not_callable'))
        bad_tools = {**self.tools, 'not_callable': None}
        with self.assertRaisesRegex(WorkflowLoadError, 'not_callable 类型不符'):
            self.write('workflow/change-review.yaml', workflow)
            load_workflow(self.profile, 'change-review',
                          CapabilityRegistry(bad_tools, self.acceptance))  # type: ignore[arg-type]
        self.acceptance['review.submit'] = must_not_run
        self.write('task/final-card.yaml', CARD.replace('review.report_matches_diff', 'review.submit'))
        self.assertEqual(self.load(workflow).tasks[-1].task.acceptance, ('review.submit',))

    def test_unknown_schema_is_rejected_at_workflow_entry(self):
        self.rejects(WORKFLOW.replace('/v1', '/v2') + IMPLEMENT,
                     'workflow/change-review.yaml → schema', '不支持', 'evolis.workflow/v2')
        self.rejects(WORKFLOW.split('\n', 1)[1] + IMPLEMENT, 'schema', '缺少入口格式标识')
        self.rejects(WORKFLOW.replace('id: change-review', 'id: wrong') + IMPLEMENT,
                     ' → id', '文件名')

    def test_unknown_fields_report_paths(self):
        for field in ('summary', 'desc', 'history', 'extensions'):
            with self.subTest(field=field):
                self.rejects(f'{field}: extra\n' + WORKFLOW + IMPLEMENT, f' → {field}：不支持')
        self.rejects(WORKFLOW + IMPLEMENT + FINAL.replace('first_review]', 'implement]') + '  extras: {}\n',
                     '节点 final_review → tasks[1].extras：不支持')
        self.rejects(WORKFLOW + IMPLEMENT.replace('rely: []', 'rely: [], <<: {}'),
                     'tasks[0].<<：不支持')
        for card, field in (
            (CARD + 'schema: evolis.workflow/v1\n', 'schema'),
            (CARD + 'allowed_tools: []\n', 'allowed_tools'),
            (CARD.replace('  - ref: review.submit', '  - {ref: review.submit, guide: extra}'), 'tools[1].guide'),
            (CARD.replace('  - method: review.report_matches_diff',
                          '  - {method: review.report_matches_diff, arguments: {}}'), 'acceptance[0].arguments'),
        ):
            with self.subTest(field=field):
                self.write('task/review.yaml', card)
                self.rejects(WORKFLOW + IMPLEMENT + REVIEW,
                             f'节点 first_review → task/review.yaml → {field}：不支持')

    def test_shape_invalid_yaml_and_path_errors(self):
        self.rejects(WORKFLOW + IMPLEMENT.replace('[]', 'implement'), 'tasks[0].rely：应为列表')
        self.rejects(WORKFLOW + IMPLEMENT.replace('uses: implement', 'uses: ../other'), 'tasks[0].uses', '文件名')
        self.rejects(WORKFLOW + IMPLEMENT.replace('rely: []', 'rely: [], prompt: null'),
                     'tasks[0].prompt：应为非空字符串')
        self.rejects(WORKFLOW + IMPLEMENT + 'id: duplicate\n', '无法读取 YAML', 'duplicate key')
        self.write('task/review.yaml', 'guide: [\n')
        self.rejects(WORKFLOW + IMPLEMENT + REVIEW, '节点 first_review → task/review.yaml', '无法读取 YAML')
        with self.assertRaisesRegex(WorkflowLoadError, 'workflow/missing.yaml.*文件不存在'):
            load_workflow(self.profile, 'missing', self.registry)
        with self.assertRaisesRegex(WorkflowLoadError, 'workflow_id.*文件名'):
            load_workflow(self.profile, r'..\escape', self.registry)
