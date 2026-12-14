"""Two-task fixture with actual Run entry, Git worktree, SQLite and native Checkout."""

from importlib.resources import files
from unittest.mock import patch
from uuid import uuid4

import test_train_pack_intake as base

from evolis.core.assets.asset_install import CAPABILITIES
from evolis.core.checkout import BUILTIN_ACCEPTANCE, Checkout
from evolis.core.session_binding import Caller, SessionBinding
from evolis.core.task_tools import dispatch_task_tool, preflight_task_tool
from evolis.train import intake

__all__: list[str] = []

_TASK = 'pack-assemble'
_TOOL = 'train_pack_assemble'


class AssemblyTests(base.PackFixture):

    def seed(self):
        return base.flow.TrainScenario.commit_file(self.repo, 'pyproject.toml', '[project]\nversion = "0.3.31"\n')

    def setUp(self):
        super().setUp()
        tags = patch('evolis.connectors.github.merge_train.GitHubTrainVcs.fixed_tags', return_value=frozenset())
        self.tags = tags.start()
        self.addCleanup(tags.stop)
        self.caller = Caller(uuid4().hex, uuid4().hex)
        self.service = SessionBinding(self.root)
        self.checkout = Checkout(self.service, BUILTIN_ACCEPTANCE)

    def begin_pack(self, *, gate=False):
        extra = ('train-pack-gate.yaml', 'train-pack-triage.yaml') if gate else ()
        stage = '  - {id: pack-gate, uses: train-pack-gate, rely: [pack-assemble]}\n' if gate else ''
        if gate and getattr(self, 'with_triage', False):
            base.board.AssetManager(self.root).mutate('install', intake.WORKFLOW)
        else:
            for name in ('train-pack-intake.yaml', 'train-pack-assemble.yaml', *extra):
                (self.root / 'task' / name).write_bytes((files('evolis.assets') / 'tasks' / name).read_bytes())
            (self.root / 'workflow' / 'evolis-train-pack.yaml').write_text(
                'schema: evolis.workflow/v1\nid: evolis-train-pack\ntasks:\n'
                '  - {id: pack-intake, uses: train-pack-intake, rely: []}\n'
                '  - {id: pack-assemble, uses: train-pack-assemble, rely: [pack-intake]}\n' + stage, encoding='utf-8')
        self.service.run(self.caller, {'workflow_name': intake.WORKFLOW}, CAPABILITIES)
        self.key = self.service.bound_run(self.caller)['run_id']
        self.assertTrue(self.checkout.submit(self.caller, intake.TASK, 'claim')['accepted'])
        selected = dispatch_task_tool(self.service, self.caller, intake.TASK, intake.TOOL, self.request)
        self.assertTrue(selected.get('ready'), selected)
        self.call = selected['call_id']
        got = self.checkout.submit(self.caller, intake.TASK, 'success', {'call_id': self.call})
        self.assertTrue(got['accepted'], got)
        self.assertTrue(self.checkout.submit(self.caller, _TASK, 'claim')['accepted'])
        self.path = self.root / 'evolis' / 'train' / 'assembly' / self.key

    def invoke(self, **extra):
        return dispatch_task_tool(self.service, self.caller, _TASK, _TOOL, {'intake_call_id': self.call, **extra})

    def accept(self, call):
        return self.checkout.submit(self.caller, _TASK, 'success', {'call_id': call})['accepted']

    def test_native_ordered_merge_after_front_reservation_and_late_d(self):
        self.assertIsNone(preflight_task_tool(intake.WORKFLOW, _TASK, _TOOL, None))
        self.assertIsNotNone(preflight_task_tool(intake.WORKFLOW, intake.TASK, _TOOL, None))
        self.assertIsNotNone(preflight_task_tool(base.PROMOTE, _TASK, _TOOL, 'git'))
        index, front, self.request = self.behind(deferred=True)
        self.begin_pack()
        self.fleet.complete(4, self.ids[-1])
        refs = base.flow.git(self.repo, 'show-ref')
        for wrong in (dict(head_sha=self.base), dict(intake_call_id=uuid4().hex), dict(ready=True)):
            self.assertIn('error', self.invoke(**wrong))
        self.assertFalse(self.path.exists())
        result = self.invoke()
        self.assertTrue(result.get('ready'), result)
        proof = result['assembly']
        self.assertEqual(proof['status'], 'assembled')
        self.assertFalse(proof['dispatchable'])
        self.assertEqual(proof['version'], '0.3.32')
        self.assertEqual([row['source_run_id'] for row in proof['merges']], self.ids[1:3])
        self.assertEqual(base.flow.git(self.path, 'ls-tree', '--name-only', 'HEAD').splitlines(),
                         ['change-2', 'change-3', 'pyproject.toml'])
        self.assertEqual(proof['tree_sha'], base.flow.git(self.path, 'rev-parse', 'HEAD^{tree}'))
        self.assertEqual(base.flow.git(self.repo, 'show-ref'), refs)
        self.assertFalse(self.accept(self.call))
        self.assertTrue(self.accept(result['call_id']))
        self.assertEqual(index.current('develop'), front)

    def test_aborted_conflict_is_only_triage_evidence(self):
        (self.repo / 'change-2').mkdir()
        target = base.flow.TrainScenario.commit_file(self.repo, 'change-2/other', 'independent upstream change')
        self.begin_pack()
        result = self.invoke()
        self.assertTrue(result.get('ready'), result)
        record = result['assembly']
        self.assertEqual(record['status'], 'conflict_for_triage')
        self.assertFalse(record['dispatchable'])
        self.assertTrue({'head_sha', 'tree_sha', 'version', 'changelog_digest'}.isdisjoint(record))
        self.assertEqual(record['base_sha'], target)
        self.assertEqual(record['conflict']['source_run_id'], self.ids[1])
        self.assertEqual(record['conflict']['path_count'], 1)
        self.assertRegex(record['conflict']['paths_digest'], '^[0-9a-f]{64}$')
        self.assertEqual(record['cursor_sha'], base.flow.git(self.path, 'rev-parse', 'HEAD'))
        self.assertEqual([m['source_run_id'] for m in record['merges']], self.ids[:1])
        self.assertEqual(base.flow.git(self.path, 'status', '--porcelain'), '')
        self.assertIsNone(base.DispatchIndex(base.board.Database.for_profile(self.root)).pack(self.key))
        with patch('evolis.train.assembly.git.assemble') as merge:
            recovered = self.invoke()
            self.assertEqual(recovered['assembly'], record)
            merge.assert_not_called()
        self.assertTrue(self.accept(recovered['call_id']))

    def test_stale_conflict_cannot_be_reused_or_accepted(self):
        (self.repo / 'change-1').mkdir()
        base.flow.TrainScenario.commit_file(self.repo, 'change-1/other', 'different upstream author')
        self.begin_pack()
        result = self.invoke()
        self.assertEqual(result['assembly']['status'], 'conflict_for_triage')
        self.assertEqual(result['assembly']['merges'], [])
        base.flow.TrainScenario.commit_file(self.repo, 'advanced', 'advanced')
        self.assertIn('error', self.invoke())
        self.assertFalse(self.accept(result['call_id']))

    def test_lost_response_reopens_exact_checkpoint_without_merging_again(self):
        self.begin_pack()
        store = self.fleet.storage
        checkpoint = base.board.QueueStorage.checkpoint

        def lost(storage, selected, receipt):
            checkpoint(storage, selected, receipt)
            raise OSError('response lost')

        with patch.object(base.board.QueueStorage, 'checkpoint', lost):
            self.assertIn('error', self.invoke())
        saved = store.read(identity='train-assembly:' + self.key)
        if not isinstance(saved, dict):
            self.fail('Missing committed assembly')
        with patch('evolis.train.assembly.git.assemble') as merge:
            result = self.invoke()
            self.assertEqual(result['assembly'], saved['assembly'])
            self.assertTrue(self.accept(result['call_id']))
            merge.assert_not_called()

    def test_retire_between_git_and_checkpoint_does_not_publish(self):
        _, front, self.request = self.behind()
        self.begin_pack()
        checkpoint = base.board.QueueStorage.checkpoint

        def retire(storage, selected, receipt):
            self.fleet.finish_dispatch(front, dict(status='passed', fixed_tag='0.3.32', merge_sha='a' * 40))
            checkpoint(storage, selected, receipt)

        with patch.object(base.board.QueueStorage, 'checkpoint', retire):
            self.assertIn('error', self.invoke())
        self.assertIsNone(self.fleet.storage.read(identity='train-assembly:' + self.key))
        self.assertTrue(self.path.is_dir())
        with patch('evolis.train.assembly.git.assemble') as merge:
            self.assertIn('error', self.invoke())
            merge.assert_not_called()

    def test_no_implicit_rebuild_after_interruption_before_commit(self):
        self.begin_pack()
        with patch('evolis.train.assembly.git.finalize_version', side_effect=OSError('interrupted')):
            self.assertIn('error', self.invoke())
        tip = base.flow.git(self.path, 'rev-parse', 'HEAD')
        self.assertEqual(self.invoke().get('error'), 'assembly_reconciliation_required')
        self.assertEqual(tip, base.flow.git(self.path, 'rev-parse', 'HEAD'))
        self.assertIsNone(self.fleet.storage.read(identity='train-assembly:' + self.key))

    def test_unknown_workspace_not_adopted_or_cleaned(self):
        self.begin_pack()
        self.path.mkdir(parents=True)
        marker = self.path / 'keep'
        marker.write_text('unknown', encoding='utf-8')
        self.assertIn('error', self.invoke())
        self.assertEqual(marker.read_text(encoding='utf-8'), 'unknown')

    def test_dirty_checkpoint_and_stale_slot_rejected(self):
        _, front, self.request = self.behind()
        self.begin_pack()
        result = self.invoke()
        self.assertTrue(result.get('ready'), result)
        extra = self.path / 'foreign'
        extra.write_text('do not delete', encoding='utf-8')
        self.assertIn('error', self.invoke())
        self.assertFalse(self.accept(result['call_id']))
        self.assertTrue(extra.is_file())
        extra.unlink()
        self.fleet.finish_dispatch(front, dict(status='passed', fixed_tag='0.3.32', merge_sha='b' * 40))
        self.assertFalse(self.accept(result['call_id']))
        self.assertIn('error', self.invoke())

    def test_published_version_and_moved_base_never_approve(self):
        self.begin_pack()
        self.tags.return_value = frozenset({'0.3.32'})
        self.assertIn('error', self.invoke())
        self.assertFalse(self.path.exists())
        self.tags.return_value = frozenset()
        result = self.invoke()
        self.assertTrue(result.get('ready'), result)
        self.tags.return_value = frozenset({'0.3.32'})
        self.assertFalse(self.accept(result['call_id']))
        self.tags.return_value = frozenset()
        base.flow.TrainScenario.commit_file(self.repo, 'later', 'advanced')
        self.assertFalse(self.accept(result['call_id']))
        self.assertIn('error', self.invoke())
