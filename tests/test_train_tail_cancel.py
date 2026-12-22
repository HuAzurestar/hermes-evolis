"""Exercise native cancellation and replacement against a disposable Profile only."""

import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import test_train_pack_assembly as fixture

from evolis.core.run_cancel import cancel_run
from evolis.surfaces.cli.cli import main
from evolis.surfaces.dashboard.dashboard_cancel import submit_cancel
from evolis.train import cancellation

__all__: list[str] = []


class TailCancelTests(fixture.base.PackFixture):
    key: str
    path: Path
    seed = fixture.AssemblyTests.seed
    begin_pack = fixture.AssemblyTests.begin_pack
    invoke = fixture.AssemblyTests.invoke

    def setUp(self):
        super().setUp()
        tags = patch('evolis.connectors.github.merge_train.GitHubTrainVcs.fixed_tags', return_value=frozenset())
        tags.start()
        self.addCleanup(tags.stop)
        self.caller = fixture.Caller(uuid4().hex, uuid4().hex)
        self.service = fixture.SessionBinding(self.root)
        self.checkout = fixture.Checkout(self.service, fixture.BUILTIN_ACCEPTANCE)
        self.index, self.front, self.request = self.behind(deferred=True)
        self.begin_pack()
        self.before = self.fetch('assembly-tail')

    def cancel(self):
        output = StringIO()
        with redirect_stdout(output):
            code = main(['run', 'cancel', self.key, '--profile-root', str(self.root), '--json'])
        self.assertEqual(code, 0)
        self.assertEqual(self.index.current('develop'), self.front)
        return json.loads(output.getvalue())

    def replace_tail(self):
        args = self.preview()
        intake = fixture.intake
        caller = fixture.Caller(uuid4().hex, uuid4().hex)
        self.service.run(caller, {'workflow_name': intake.WORKFLOW}, fixture.CAPABILITIES)
        self.assertTrue(self.checkout.submit(caller, intake.TASK, 'claim')['accepted'])
        return fixture.dispatch_task_tool(self.service, caller, intake.TASK, intake.TOOL, args)

    def test_cancel_clean_checkpoint_releases_only_tail_and_keeps_history(self):
        saved = self.invoke()['assembly']
        self.fleet.complete(4, self.ids[-1])
        self.assertTrue(self.cancel()['changed'])
        view = self.fetch('assembly-tail')
        self.assertIsNone(view['reservation'])
        self.assertEqual(view['reservation_revision'], self.before['reservation_revision'] + 1)
        self.assertEqual(view['dispatch_slot'], self.before['dispatch_slot'])
        self.assertEqual(fixture.base.flow.git(self.path, 'rev-parse', 'HEAD'), saved['head_sha'])
        self.assertTrue(self.fetch('assembly/' + self.request['operation_id'])['stale'])
        result = self.replace_tail()
        self.assertTrue(result.get('ready'), result)
        replacement = self.fetch('assembly-tail')
        self.assertNotEqual(replacement['reservation']['pack_run_id'], self.key)
        self.assertFalse(self.cancel()['changed'])
        self.assertEqual(self.fetch('assembly-tail'), replacement)

    def test_dashboard_before_assembly_releases_without_touching_front(self):
        rev = self.service.store.read(self.key)['revision']
        submit_cancel(self.root, self.key, dict(run_id=[self.key], revision=[str(rev)], confirm=['cancel']))
        self.assertIsNone(self.fetch('assembly-tail')['reservation'])
        self.assertTrue(self.fetch('assembly/' + self.request['operation_id'])['stale'])
        self.assertFalse(self.path.exists())
        self.assertEqual(self.index.current('develop'), self.front)

    def test_recover_interrupted_cancellation_only_on_new_claim(self):
        self.invoke()
        cancel_run(self.root, self.key)
        self.assertEqual(self.fetch('assembly-tail'), self.before)
        result = self.replace_tail()
        self.assertTrue(result.get('ready'), result)
        self.assertEqual(self.fetch('assembly-tail')['reservation']['pack_run_id'], result['run_id'])
        self.assertEqual(self.index.current('develop'), self.front)

    def test_late_reconciler_cannot_release_replacement_on_same_front(self):
        storage = self.fleet.storage
        stale = storage.snapshot()
        old = stale['tail_selection']
        self.cancel()
        with self.assertRaisesRegex(RuntimeError, 'stale_tail'):
            storage.claim_preview(old)
        result = self.replace_tail()
        self.assertTrue(result.get('ready'), result)
        new = storage.snapshot()
        self.assertEqual(stale['tail_fence'], new['tail_fence'])
        self.assertNotEqual(old['operation_id'], new['tail_holder'])
        self.assertFalse(cancellation.reconcile(self.root, storage, stale, self.key))
        self.assertFalse(cancellation.reconcile(self.root, storage, new, self.key))
        self.assertEqual(storage.snapshot(), new)
        self.assertEqual(self.index.current('develop'), self.front)

    def test_same_head_replacement_tree_is_not_the_recorded_tree(self):
        proof = self.invoke()['assembly']
        original = self.path.with_name('previous')
        git = fixture.base.flow.git
        git(self.repo, 'worktree', 'move', str(self.path), str(original))
        git(self.repo, 'worktree', 'add', '--detach', str(self.path), proof['head_sha'])
        self.cancel()
        self.assertEqual(self.fetch('assembly-tail'), self.before)
        self.assertEqual(self.replace_tail().get('error'), 'tail_reserved')
        for path in (self.path, original):
            self.assertEqual(git(path, 'rev-parse', 'HEAD'), proof['head_sha'])

    def test_dirty_checkpoint_and_dangling_link_are_never_released(self):
        self.invoke()
        marker = self.path / 'retain'
        marker.write_text('untouched', encoding='utf-8')
        self.cancel()
        self.assertEqual(self.fetch('assembly-tail'), self.before)
        self.assertEqual(marker.read_text(encoding='utf-8'), 'untouched')
        original = self.path.with_name('moved')
        self.path.rename(original)
        self.path.symlink_to(self.root / 'missing')
        self.assertEqual(self.replace_tail().get('error'), 'tail_reserved')
        self.assertTrue(self.path.is_symlink())
        self.assertEqual((original / 'retain').read_text(encoding='utf-8'), 'untouched')

    def test_cancel_while_checkpoint_in_flight_needs_fresh_reconciliation(self):
        checkpoint = fixture.base.board.QueueStorage.checkpoint

        def interrupt(storage, selection, receipt):
            checkpoint(storage, selection, receipt)
            self.cancel()
            self.assertEqual(self.fetch('assembly-tail'), self.before)

        with patch.object(fixture.base.board.QueueStorage, 'checkpoint', interrupt):
            result = self.invoke()
        self.assertTrue(result.get('late_after_stop'), result)
        self.assertEqual(self.fetch('assembly-tail'), self.before)
        self.assertTrue(self.replace_tail().get('ready'))
        self.assertEqual(self.index.current('develop'), self.front)

    def test_rollback_keeps_reservation_until_verified_retry(self):
        storage = self.fleet.storage
        with patch('evolis.storage.train_dispatch.append_audit', side_effect=OSError('no audit')):
            self.assertTrue(self.cancel()['changed'])
        self.assertEqual(self.fetch('assembly-tail'), self.before)
        self.assertTrue(self.replace_tail().get('ready'))
        with storage.database.connect() as conn:
            rows = conn.execute('SELECT details_json FROM audit_events WHERE event_type = ?',
                                ('merge_train.tail_released',)).fetchall()
        self.assertEqual(len(rows), 1)
        recorded = json.loads(rows[0][0])
        self.assertEqual(recorded['operation_id'], self.request['operation_id'])
        self.assertEqual(recorded['pack_run_id'], self.key)
        self.assertEqual(recorded['cancel_revision'], self.service.store.read(self.key)['revision'])
        self.assertEqual(recorded['reservation_revision'], self.before['reservation_revision'] + 1)

    def test_live_or_paused_owner_cannot_be_retired(self):
        self.remote.reset_mock()
        self.assertEqual(self.replace_tail().get('error'), 'tail_reserved')
        self.remote.assert_not_called()
        self.service.store.set_execution(self.key, allowed=False)
        self.assertEqual(self.replace_tail().get('error'), 'tail_reserved')
        self.assertEqual(self.fetch('assembly-tail')['reservation'], self.before['reservation'])
        self.assertEqual(self.index.current('develop'), self.front)

    def test_concurrent_replacement_between_probe_and_cas_is_preserved(self):
        storage = self.fleet.storage
        pending = storage.snapshot()
        cancel_run(self.root, self.key)
        commit = storage.retire_cancelled_tail
        advanced = {}

        def race(view, saved, revision, unchanged):
            replacement = self.replace_tail()
            self.assertTrue(replacement.get('ready'), replacement)
            advanced.update(storage.snapshot())
            return commit(view, saved, revision, unchanged)

        with patch.object(storage, 'retire_cancelled_tail', race):
            self.assertFalse(cancellation.reconcile(self.root, storage, pending, self.key))
        self.assertTrue(advanced)
        self.assertNotEqual(advanced['tail_holder'], pending['tail_holder'])
        self.assertEqual(storage.snapshot(), advanced)
        self.assertEqual(self.index.current('develop'), self.front)

    def test_foreign_tree_appearing_between_probe_and_cas_prevents_release(self):
        storage = self.fleet.storage
        pending = storage.snapshot()
        cancel_run(self.root, self.key)
        commit = storage.retire_cancelled_tail
        marker = self.path / 'do-not-touch'

        def replace(view, saved, revision, unchanged):
            self.path.mkdir(parents=True)
            marker.write_text('foreign', encoding='utf-8')
            return commit(view, saved, revision, unchanged)

        with patch.object(storage, 'retire_cancelled_tail', replace):
            self.assertFalse(cancellation.reconcile(self.root, storage, pending, self.key))
        self.assertEqual(marker.read_text(encoding='utf-8'), 'foreign')
        self.assertEqual(storage.snapshot(), pending)

    def test_interrupted_tree_with_no_checkpoint_remains_quarantined(self):
        with patch('evolis.train.assembly.git.finalize_version', side_effect=OSError('interrupted')):
            self.assertIn('error', self.invoke())
        tip = fixture.base.flow.git(self.path, 'rev-parse', 'HEAD')
        self.cancel()
        self.assertEqual(self.replace_tail().get('error'), 'tail_reserved')
        self.assertEqual(fixture.base.flow.git(self.path, 'rev-parse', 'HEAD'), tip)
        self.assertEqual(self.fetch('assembly-tail')['reservation'], self.before['reservation'])

    def test_unknown_tree_cannot_be_adopted_removed_or_released(self):
        self.path.mkdir(parents=True)
        marker = self.path / 'foreign'
        marker.write_text('retain', encoding='utf-8')
        self.assertTrue(self.cancel()['changed'])
        self.assertEqual(self.replace_tail().get('error'), 'tail_reserved')
        self.assertEqual(marker.read_text(encoding='utf-8'), 'retain')
        self.assertEqual(self.fetch('assembly-tail')['reservation'], self.before['reservation'])
