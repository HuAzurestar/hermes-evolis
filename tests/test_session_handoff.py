from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from legacy_block_fixture import legacy_block, seed_historical

from evolis.connectors.git.workspace import run_git
from evolis.core.checkout import Checkout
from evolis.core.run_store import RunConflictError
from evolis.core.session_binding import Caller, ControlDenied, SessionBinding, binding_epoch, require_execution
from evolis.core.workflow import CapabilityRegistry


class SessionHandoffTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.profile = self.root / 'profile'
        (self.profile / 'workflow').mkdir(parents=True)
        (self.profile / 'task').mkdir()
        (self.profile / 'task/a.yaml').write_text(
            'title: First\nguide: Frozen guide\ntools: []\nacceptance: []\n', encoding='utf-8')
        self.registry = CapabilityRegistry({}, {})
        self.service = SessionBinding(self.profile)
        self.store = self.service.store
        self.original, self.next = Caller('original', 'private-route'), Caller('replacement', 'private-route')

    def create(self, *, git=False):
        (self.profile / 'workflow/demo.yaml').write_text(
            'schema: evolis.workflow/v1\nid: demo\n' + ('workspace: git\n' if git else '')
            + 'tasks:\n  - {id: a, uses: a, rely: []}\n', encoding='utf-8')
        self.run_id = self.service.run(self.original, {'workflow_name': 'demo'}, self.registry)['run_id']
        return self.store.read(self.run_id)

    def claim(self):
        Checkout(self.service, {}).submit(self.original, 'a', 'claim')
        return self.store.read(self.run_id)

    def handoff(self, snapshot):
        return self.service.handoff(self.run_id, self.next.session_id, expected_revision=snapshot['revision'],
                                    source='dashboard')

    def test_atomic_rotation_reconnect_and_multiple_epochs(self):
        self.assertEqual(binding_epoch(self.create()), 1)
        before = self.claim()
        receipt = self.handoff(before)
        committed = self.store.read(self.run_id)
        self.assertEqual(committed['revision'], before['revision'] + 1)
        self.assertEqual(committed['task_states'], before['task_states'])
        self.assertEqual(committed['definition'], before['definition'])
        self.assertEqual(committed['decisions'][:-1], before['decisions'])
        self.assertEqual(committed['control']['delegations'], {})
        handoff = committed['decisions'][-1]
        self.assertEqual((handoff['kind'], handoff['action'], handoff['source']), ('run_takeover', 'handoff', 'dashboard'))
        self.assertEqual((handoff['previous_session_id'], handoff['session_id']), ('original', 'replacement'))
        self.assertEqual((handoff['previous_binding_epoch'], handoff['binding_epoch']), (1, 2))
        self.assertNotEqual(handoff['binding_id'], handoff['previous_binding_id'])
        self.assertEqual(receipt['delivery_status'], 'not_attempted')
        self.assertEqual(receipt['session_connection'], 'reconnect_required')
        self.assertNotIn('private-route', json.dumps(handoff))
        with self.assertRaises(ControlDenied):
            self.service.run(self.original, {'run_id': self.run_id}, self.registry)
        with self.assertRaises(ControlDenied):
            self.service.bound_run(self.next)
        self.assertIsNone(self.service.guide_context(self.next))
        after = SessionBinding(self.profile)
        view = after.run(self.next, {'run_id': self.run_id}, self.registry)
        self.assertEqual(view['guide'], 'Frozen guide')
        self.assertEqual(view['handoff_context'], receipt['handoff_context'])
        self.assertEqual(json.loads(after.guide_context(self.next) or '{}')['binding_epoch'], 2)
        connected = after.bound_run(self.next)
        with self.assertRaises(ControlDenied):
            require_execution(connected, self.next, task_id='a', claim_id=before['control']['claims']['a']['claim_id'])
        require_execution(connected, self.next, task_id='a', claim_id=connected['control']['claims']['a']['claim_id'])
        third = after.handoff(self.run_id, 'third', expected_revision=connected['revision'])
        self.assertEqual(third['binding_epoch'], 3)
        self.assertEqual(binding_epoch(after.store.read(self.run_id)), 3)
        with self.assertRaises(ControlDenied):
            after.run(self.next, {'run_id': self.run_id}, self.registry)

    def test_legacy_epoch_is_derived_and_logged_out_recovery_is_audited(self):
        created = self.create()
        # Exercise old committed JSON without an explicit epoch.
        control = created['control']
        del control['binding']['binding_epoch']
        new_binding = {'session_id': self.original.session_id, 'session_key': self.original.session_key,
                       'binding_id': 'historic-next-binding'}
        self.store.commit(self.run_id, expected_revision=0, task_states={}, control={**control, 'binding': new_binding},
                          decision={'kind': 'run_takeover', 'binding_id': new_binding['binding_id'],
                                    'session_id': self.original.session_id})
        self.service.logout(self.original)
        released = self.store.read(self.run_id)
        self.assertEqual(binding_epoch(released), 2)
        receipt = self.handoff(released)
        self.assertEqual(receipt['binding_epoch'], 3)
        self.assertEqual(self.store.read(self.run_id)['decisions'][-1]['previous_session_id'], 'original')

    def test_failed_publication_and_concurrent_cas(self):
        before = self.create()
        with (patch('evolis.core.run_store._replace', side_effect=OSError('fixture failed to publish')),
              self.assertRaises(OSError)):
            self.handoff(before)
        self.assertEqual(self.store.read(self.run_id), before)

        def try_handoff(session_id):
            try:
                return self.service.handoff(self.run_id, session_id, expected_revision=before['revision'])
            except RunConflictError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            winners = [receipt for receipt in pool.map(try_handoff, ['one', 'two']) if receipt]
        self.assertEqual(len(winners), 1)
        self.assertEqual(self.store.read(self.run_id)['control']['binding']['session_id'], winners[0]['session_id'])
        self.assertEqual(winners[0]['binding_epoch'], 2)

    def test_native_wait_does_not_transfer_and_cannot_be_answered_by_chat(self):
        self.create()
        claimed = self.claim()
        seed_historical(self.store, self.run_id, expected_revision=claimed['revision'], task_states={'a': 'B'},
                        decision={'kind': 'clarify_wait', 'task_name': 'a', 'to': 'B',
                                  'retry_form': [{'question': 'private form', 'choices': ['private approval']}],
                                  **claimed['control']['claims']['a']})
        received = self.handoff(self.store.read(self.run_id))
        self.assertEqual(received['handoff_context']['pending_approval'], 'native_wait_not_transferred')
        self.assertNotIn('private form', json.dumps(received))
        self.assertEqual(self.store.read(self.run_id)['control']['claims'], {})
        view = self.service.run(self.next, {'run_id': self.run_id}, self.registry)
        self.assertEqual((view['state'], view['next']), ('B', 'none'))
        self.assertIsNone(self.service.resume_human_reply(self.next, 'new-turn', 'new-reply'))
        with self.assertRaises(ValueError):
            self.store.unblock(self.run_id, 'a', expected_revision=self.store.read(self.run_id)['revision'])

    def test_ordinary_block_remains_recoverable(self):
        self.create()
        self.claim()
        legacy_block(self.store, self.run_id, 'a', 'blocked', {'reason': 'ordinary blocker'})
        received = self.handoff(self.store.read(self.run_id))
        self.assertNotIn('pending_approval', received['handoff_context'])
        self.assertNotIn('ordinary blocker', json.dumps(received))
        view = self.service.run(self.next, {'run_id': self.run_id}, self.registry)
        self.assertEqual(view['next'], 'wait_for_human_reply')
        self.assertIsNotNone(self.service.resume_human_reply(self.next, 'new-turn', 'new-reply'))

    def test_await_child_context_does_not_expose_or_adopt_the_handle(self):
        self.create()
        claimed = self.claim()
        control = claimed['control']
        control['await'] = {'operation_id': 'original-operation', 'handle': 'private-handle'}
        waiting = self.store.commit(self.run_id, expected_revision=claimed['revision'], task_states={'a': 'Q'},
                                    control=control, decision={'kind': 'await_operation', 'task_name': 'a',
                                    'operation_id': 'original-operation', 'status': 'waiting',
                                    'handle': 'private-handle', **control['claims']['a']})
        receipt = self.handoff(waiting)
        self.assertEqual(receipt['handoff_context']['await_readback'], {
            'operation_id': 'original-operation', 'outcome': 'unknown', 'redispatch_allowed': False})
        self.assertNotIn('private-handle', json.dumps(receipt))
        after = self.store.read(self.run_id)
        self.assertEqual(after['task_states'], {'a': 'Q'})
        self.assertEqual(after['control']['claims'], {})
        self.assertEqual(after['control']['await'], {'operation_id': 'original-operation'})

    def test_provider_wait_is_not_orphaned(self):
        self.create()
        claimed = self.claim()
        control = claimed['control']
        control['await'] = {'operation_id': 'provider-operation'}
        waiting = self.store.commit(self.run_id, expected_revision=claimed['revision'], task_states={'a': 'Q'},
                                    control=control, decision={'kind': 'external_operation_started', 'task_name': 'a',
                                    'operation_id': 'provider-operation', 'status': 'waiting',
                                    **control['claims']['a']})
        with self.assertRaisesRegex(ControlDenied, 'waiting provider operation'):
            self.handoff(waiting)
        self.assertEqual(self.store.read(self.run_id), waiting)

    def test_handoff_reads_live_git_and_only_safe_current_receipt_facts(self):
        repo = self.root / 'repo'
        repo.mkdir()
        run_git(repo, 'init', '-q')
        (repo / 'tracked').write_text('base', encoding='utf-8')
        run_git(repo, 'add', '.')
        run_git(repo, 'commit', '-qm', 'fixture',
                config=('-c', 'user.name=Fixture', '-c', 'user.email=test@example.org'))
        (self.profile / '.env').write_text(f'TEST_REPO_DIR={repo}\nWORKSPACE_ROOT=../worktrees\n', encoding='utf-8')
        initial = self.create(git=True)
        worktree = Path(initial['workspace']['worktree'])
        run_git(worktree, 'switch', '-qc', 'fixture-branch')
        (worktree / 'private-untracked-file').write_text('private file contents', encoding='utf-8')
        claimed = self.claim()
        identity = {'task_name': 'a', **claimed['control']['claims']['a']}
        safe_pr = 'https://github.com/example/repo/pull/17'
        before = self.store.commit(self.run_id, expected_revision=claimed['revision'], task_states={}, decision={
            'kind': 'task_tool_finished', 'tool_name': 'evolis_github_draft', 'call_id': 'draft', 'status': 'ok',
            'result': {'pr_url': safe_pr, 'head_sha': 'a' * 40, 'internal_result': 'private payload'}, **identity})
        before = self.store.commit(self.run_id, expected_revision=before['revision'], task_states={}, decision={
            'kind': 'task_tool_finished', 'tool_name': 'evolis_github_draft', 'call_id': 'late', 'status': 'ok',
            'late_after_takeover': True, 'result': {'pr_url': 'https://github.com/example/repo/pull/99',
                                                    'head_sha': 'b' * 40}, **identity})
        before = self.store.commit(self.run_id, expected_revision=before['revision'], task_states={}, decision={
            'kind': 'stalled_alert', 'stalled_alert': {'task_name': 'a', 'consecutive_idle_turns': 3,
            'reason': 'ci_not_triggered', 'fingerprint': 'private fingerprint'}, **identity})
        context = self.handoff(before)['handoff_context']
        self.assertEqual(context['task'], {'name': 'a', 'state': 'R'})
        self.assertEqual(context['git'], {'head_sha': run_git(worktree, 'rev-parse', 'HEAD'),
                                          'branch': 'fixture-branch', 'status': 'dirty'})
        self.assertEqual(context['pr'], {'url': safe_pr, 'head_sha': 'a' * 40, 'source': 'committed_receipt'})
        self.assertEqual(context['stalled'], {'reason': 'ci_not_triggered', 'revision': before['revision'],
                                              'consecutive_idle_turns': 3})
        self.assertNotIn('private', json.dumps(context))
        self.assertNotIn(str(worktree), json.dumps(context))
