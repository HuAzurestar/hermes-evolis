"""Offline checks for the POLA-97 math-paper landing boundary."""
from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
import unittest
from unittest.mock import Mock, patch

import evolis.math_landing as land
from evolis import builtin_collaboration, builtin_pipeline
from evolis.asset_install import AssetManager, CAPABILITIES
from evolis.checkout import BUILTIN_ACCEPTANCE, Checkout
from evolis.interaction import begin_interaction, resolve_interaction
from evolis.session_binding import Caller, SessionBinding
from evolis.task_tools import dispatch_task_tool
from evolis.workflow_config import SCHEMA, save_override
from evolis.workspace import WorkspaceError, _git


REPO, BASE, HEAD, LEAN = 'example/paper', 'a' * 40, 'b' * 40, 'c' * 40
DECISION = '11111111-1111-4111-8111-111111111111'
REVIEWER = '66666666-6666-4666-8666-666666666666'
REVIEW_INTERACTION = 'f' * 32
TREE, MERGE = 'd' * 40, 'e' * 40
NOW = 1800000000
IDENTITY = dict(repository=REPO, pr_number=17, head_sha=HEAD,
                comment_id='22222222-2222-4222-8222-222222222222',
                attachment_id='33333333-3333-4333-8333-333333333333',
                issue_id='44444444-4444-4444-8444-444444444444',
                workspace_id='55555555-5555-4555-8555-555555555555')


class MathLandingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path('/unused-profile')
        self.cwd = Path('/unused-worktree')
        verdict = dict(state='approved', ready=True, identity=deepcopy(IDENTITY))
        self.snapshot: dict[str, Any] = dict(definition={'id': 'math-paper'}, task_states={'review': 'S'}, decisions=[])
        self.snapshot['decisions'].extend([{'kind': 'run_stop'}, {'kind': 'run_resume'}])
        historical = dict(task_name='review', claim_id='claim-review', binding_id='review-binding')
        self.snapshot['decisions'].extend([
            dict(kind='task_tool_finished', call_id='pdf-offer', status='ok', tool_name=land.math.REVIEW,
                 result=dict(state='in_review', identity=deepcopy(IDENTITY), reviewer_id=REVIEWER,
                             evolis_ask=land.paper.review_form(IDENTITY), ready=False), **historical),
            dict(kind='interaction_wait', interaction_id=REVIEW_INTERACTION, pdf_review_offer='pdf-offer',
                 stop_revision=1, **historical),
            dict(kind='interaction_result', interaction_id=REVIEW_INTERACTION, pdf_review_offer='pdf-offer',
                 stop_revision=1, source='hermes', pdf_review_result=verdict, **historical),
        ])
        for task, tool, result in [('lean', 'evolis_math_lean', {'deliverable': {'head_sha': LEAN}}),
                                   ('review', land.math.REVIEW, {**deepcopy(verdict), 'interaction_id': REVIEW_INTERACTION})]:
            binding = historical if task == 'review' else dict(task_name=task, claim_id='claim-lean', binding_id='binding')
            self.snapshot['decisions'].extend([
                dict(kind='task_tool_finished', call_id=task, status='ok', tool_name=tool, result=result, **binding),
                dict(kind='checkout', action='success', to='S', metadata={'call_id': task}, **binding),
            ])
        self.mock(land, 'bound_worktree', self.cwd)
        self.mock(land, 'github_origin', (f'https://github.com/{REPO}.git', REPO))
        self.mock(land.gh, '_origin', None)
        self.mock(land.math, '_verified_plan', {'reviewer_id': REVIEWER})
        self.pdf = self.mock(land.math, '_current_pdf', deepcopy(IDENTITY))
        self.reviewer = self.mock(land.paper, 'require_native_reviewer', None)
        self.write = self.mock(land.gh, '_cli', None)
        self.multica_write = self.mock(land.gh, '_multica_cli', None)
        self.mock(land.gh, '_ref', None).side_effect = lambda cwd, branch: 'refs/heads/' + branch
        self.remote = self.mock(land.gh, '_remote', None)
        self.remote.side_effect = lambda cwd, ref: {'refs/heads/draft': HEAD, 'refs/heads/main': BASE}[ref]
        self.pr = {'number': 17, 'head': {'repo': {'full_name': REPO}, 'sha': HEAD, 'ref': 'draft'},
                   'base': {'repo': {'full_name': REPO}, 'sha': BASE, 'ref': 'main'},
                   'state': 'open', 'merged': False, 'draft': True}
        self.github = self.mock(land.gh, '_gh', None)
        self.github.side_effect = self.read_github

    def mock(self, module, name, result):
        p = patch.object(module, name, return_value=result)
        self.addCleanup(p.stop)
        return p.start()

    def read_github(self, cwd, path):
        if path == f'repos/{REPO}/git/commits/{HEAD}':
            return {'sha': HEAD, 'tree': {'sha': TREE}}
        for ancestor in (BASE, LEAN):
            if path == f'repos/{REPO}/compare/{ancestor}...{HEAD}':
                return {'status': 'ahead', 'merge_base_commit': {'sha': ancestor}}
        if path == f'repos/{REPO}/pulls/17':
            return deepcopy(self.pr)
        raise AssertionError(f'Unexpected GitHub action: {path}')

    def tearDown(self):
        if not getattr(self, 'expects_merge', False):
            self.write.assert_not_called()
        self.multica_write.assert_not_called()

    def test_frozen_preferences_never_authorize_landing(self):
        for mode in ('direct', 'manual', 'multica'):
            self.snapshot['execution_scope'] = {'workflow_config': {'landing': {
                'landing_mode': mode, 'merge_method': 'merge', 'auto_ready_on_approve': True}}}
            with self.subTest(mode=mode):
                before = deepcopy(self.snapshot)
                result = land.preflight(self.root, self.snapshot)
                self.assertEqual(result['state'], 'separate_landing_authorization_required')
                self.assertEqual(result['landing_policy'], before['execution_scope']['workflow_config']['landing'])
                self.assertEqual((result['target_branch'], result['base_sha'], result['lean_head_sha']),
                                 ('main', BASE, LEAN))
                self.assertEqual(result['identity'], IDENTITY)
                self.assertEqual(result['review_interaction_id'], REVIEW_INTERACTION)
                self.assertEqual(self.snapshot, before)
        self.reviewer.assert_called_with(self.root, REVIEWER)

    def test_legacy_defaults_are_read_only(self):
        result = land.preflight(self.root, self.snapshot)
        self.assertEqual(result['landing_policy'], {'landing_mode': 'manual', 'merge_method': 'merge',
                                                    'auto_ready_on_approve': False})

    def test_uncommitted_and_late_approval_cannot_preflight(self):
        checkout = self.snapshot['decisions'].pop()
        with self.assertRaisesRegex(WorkspaceError, 'accepted review receipt'):
            land.preflight(self.root, self.snapshot)
        self.snapshot['decisions'][-1]['late_after_takeover'] = True
        self.snapshot['decisions'].append(checkout)
        with self.assertRaisesRegex(WorkspaceError, 'accepted review receipt'):
            land.preflight(self.root, self.snapshot)
        self.github.assert_not_called()

    def test_historical_comment_requires_fresh_native_review(self):
        review = self.snapshot['decisions'][-2]['result']
        del review['interaction_id']
        review['decision_comment_id'] = DECISION
        with self.assertRaisesRegex(WorkspaceError, 'legacy comments require fresh native review'):
            land.preflight(self.root, self.snapshot)
        self.github.assert_not_called()

    def test_native_approval_must_have_an_exact_historical_offer_wait_and_answer(self):
        decisions = self.snapshot['decisions']
        for index, change in (
            (2, {'late_after_takeover': True}), (2, {'result': {**decisions[2]['result'], 'reviewer_id': DECISION}}),
            (3, {'pdf_review_offer': 'other-offer'}), (3, {'interaction_id': 'e' * 32}),
            (4, {'binding_id': 'binding'}), (4, {'claim_id': 'another-claim'}), (4, {'stop_revision': 2}),
            (4, {'source': 'multica'}), (4, {'pdf_review_result': {'state': 'revision_required'}}),
            (4, {'pdf_review_result': {**decisions[4]['pdf_review_result'], 'identity': {**IDENTITY, 'head_sha': LEAN}}}),
        ):
            with self.subTest(index=index, change=change):
                self.snapshot['decisions'] = deepcopy(decisions)
                self.snapshot['decisions'][index].update(change)
                with self.assertRaisesRegex(WorkspaceError, 'lacks a matching'):
                    land.preflight(self.root, self.snapshot)
        for answer_index in (None, -1, len(decisions)):
            with self.subTest(answer_index=answer_index):
                self.snapshot['decisions'] = deepcopy(decisions)
                answer = self.snapshot['decisions'].pop(4)
                if answer_index is not None:
                    self.snapshot['decisions'].insert(answer_index, answer)
                with self.assertRaisesRegex(WorkspaceError, 'lacks a matching committed native PDF decision'):
                    land.preflight(self.root, self.snapshot)
        self.github.assert_not_called()

    def test_historical_review_survives_new_landing_binding_and_stop_generation(self):
        self.enable()
        self.snapshot['decisions'][4]['source'] = 'evolis_dashboard'
        self.snapshot['decisions'].extend([{'kind': 'run_stop'}, {'kind': 'run_resume'}])
        self.snapshot['control']['stop_revision'] = len(self.snapshot['decisions']) - 1
        offer = self.offer()
        self.assertEqual(offer['authorization']['scope']['review_interaction_id'], REVIEW_INTERACTION)
        self.assertIn(REVIEW_INTERACTION, offer['clarify']['questions'][0]['question'])
        self.authorize.assert_not_called()

    def test_landing_requires_current_native_operator_authorization(self):
        self.reviewer.side_effect = WorkspaceError('native_reviewer_id is not authorized')
        with self.assertRaisesRegex(WorkspaceError, 'native_reviewer_id'):
            land.preflight(self.root, self.snapshot)
        self.github.assert_not_called()

    def test_incompatible_method_fails_closed(self):
        for method in ('squash', 'rebase'):
            self.snapshot['execution_scope'] = {'workflow_config': {'landing': {'merge_method': method}}}
            with self.subTest(method=method), self.assertRaisesRegex(WorkspaceError, 'requires the merge'):
                land.preflight(self.root, self.snapshot)
        self.github.assert_not_called()

    def test_changed_pdf_blocks_preflight(self):
        self.pdf.return_value = {**IDENTITY, 'attachment_id': DECISION}
        with self.assertRaisesRegex(WorkspaceError, 'PDF differs'):
            land.preflight(self.root, self.snapshot)
        self.github.assert_not_called()

    def test_source_or_base_drift_blocks_preflight(self):
        for head, base in ((LEAN, BASE), (HEAD, LEAN)):
            self.remote.side_effect = lambda cwd, ref: {'refs/heads/draft': head, 'refs/heads/main': base}[ref]
            with self.subTest(head=head, base=base), self.assertRaisesRegex(WorkspaceError, 'live head and target'):
                land.preflight(self.root, self.snapshot)
        self.remote.side_effect = [HEAD, BASE, HEAD, LEAN]
        with self.assertRaisesRegex(WorkspaceError, 'live head and target'):
            land.preflight(self.root, self.snapshot)

    def test_target_and_proof_must_be_ancestors(self):
        for sha, error in ((BASE, 'live target must be an ancestor'), (LEAN, 'accepted Lean commit')):
            self.github.side_effect = lambda cwd, path: ({'status': 'diverged'} if f'compare/{sha}' in path
                                                         else self.read_github(cwd, path))
            with self.subTest(sha=sha), self.assertRaisesRegex(WorkspaceError, error):
                land.preflight(self.root, self.snapshot)

    def enable(self, mode='direct', auto_ready=True):
        self.snapshot['definition']['tasks'] = [{'id': land.TASK, 'rely': ['review'], 'task': {'tools': [land.LAND]}}]
        self.snapshot['execution_scope'] = {'workflow_config': {land.PAPER_LANDING: True, 'landing': {
            'landing_mode': mode, 'merge_method': 'merge', 'auto_ready_on_approve': auto_ready}}}
        self.claim = {'task_name': land.TASK, 'claim_id': 'land-claim', 'binding_id': 'binding'}
        self.snapshot['control'] = {'binding': {'binding_id': 'binding'},
                                    'claims': {land.TASK: {'claim_id': 'land-claim'}}}
        self.snapshot['run_id'] = 'a' * 32
        self.authorize = Mock()
        self.mock(land.time, 'time', NOW)
        self.ready = self.mock(land.gh, '_ready_for_review', None)
        self.permission = self.mock(builtin_pipeline, '_merge_permission', True)

    def run_tool(self, **args):
        return land.execute(self.root, self.snapshot, self.cwd, land.LAND, args, self.authorize)

    def offer(self):
        offer = self.run_tool(request_approval=True)
        self.snapshot['decisions'].append(dict(kind='task_tool_finished', call_id='offer', tool_name=land.LAND,
                                              status='ok', result=offer, **self.claim))
        return offer

    def grant(self, **kwargs):
        self.snapshot['decisions'].append(dict(kind='interaction_result', **{
            **self.claim, 'development_approval': 'offer', 'approved_at': NOW, **kwargs}))

    def test_no_write_without_active_exact_approval(self):
        self.enable()
        self.assertEqual(self.run_tool()['state'], 'paper_landing_preflight')
        with self.assertRaisesRegex(WorkspaceError, 'No exact landing approval'):
            self.run_tool(land=True)
        form = self.offer()['clarify']['questions']
        self.assertEqual(land.approval_context(self.snapshot, land.TASK, 'land-claim', form), 'offer')
        self.assertIsNone(land.approval_context(self.snapshot, land.TASK, 'land-claim', [dict(form[0], question='near match')]))
        for drift in ({'claim_id': 'retired'}, {'binding_id': 'retired'}, {'stop_revision': 8},
                      {'approved_at': NOW - land.GRANT_TTL}, {'development_approval': 'different'},
                      {'development_approval': None, 'development_declined': 'offer'}):
            with self.subTest(drift=drift):
                self.grant(**drift)
                with self.assertRaisesRegex(WorkspaceError, 'no longer active'):
                    self.run_tool(land=True)
                self.snapshot['decisions'].pop()
        self.grant()
        self.pr['base']['ref'] = 'new-target'
        self.remote.side_effect = lambda cwd, ref: HEAD if ref.endswith('/draft') else BASE
        with self.assertRaisesRegex(WorkspaceError, 'No exact landing approval'):
            self.run_tool(land=True)
        self.ready.assert_not_called()
        self.authorize.assert_not_called()

    def test_manual_never_merges_and_ready_is_optional(self):
        self.enable('manual', auto_ready=False)
        self.offer()
        self.grant()
        self.assertEqual(self.run_tool(land=True)['state'], 'manual_landing_required')
        self.ready.assert_not_called()
        self.authorize.assert_not_called()
        self.permission.assert_not_called()

    def test_readback_verifies_exact_merge_parents_and_reviewed_tree_in_real_git(self):
        with TemporaryDirectory() as tmp:
            _git(tmp, 'init', '--quiet', '--object-format=sha1')
            _git(tmp, 'config', 'user.email', 'fixture@example.invalid')
            _git(tmp, 'config', 'user.name', 'Fixture')
            empty = _git(tmp, 'write-tree')
            base = _git(tmp, 'commit-tree', empty, '-m', 'base')
            lean = _git(tmp, 'commit-tree', empty, '-p', base, '-m', 'proof')
            (Path(tmp) / 'paper.tex').write_text('Reviewed paper\n')
            _git(tmp, 'add', 'paper.tex')
            tree = _git(tmp, 'write-tree')
            head = _git(tmp, 'commit-tree', tree, '-p', lean, '-m', 'manuscript')
            merge = _git(tmp, 'commit-tree', tree, '-p', base, '-p', head, '-m', 'merge')
            wrong_parents = _git(tmp, 'commit-tree', tree, '-p', base, '-m', 'squash')
            wrong_tree = _git(tmp, 'commit-tree', empty, '-p', base, '-p', head, '-m', 'wrong tree')
            facts = {'policy': {'repository': REPO, 'url': tmp, 'base_branch': 'main'}, 'head_sha': head,
                     'base_sha': base, 'tree_sha': tree, 'pr_number': 17, 'source_branch': 'draft', 'target_branch': 'main'}
            self.pr['head']['sha'] = head
            self.pr.update(state='closed', merged=True,
                           merged_at=datetime.fromtimestamp(NOW, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'))
            grant = ('offer', NOW, NOW + 30)
            for commit in (merge, wrong_parents, wrong_tree):
                with self.subTest(commit=commit):
                    _git(tmp, 'update-ref', 'refs/heads/main', commit)
                    self.pr['merge_commit_sha'] = commit
                    if commit == merge:
                        result = land._verify_merge(tmp, self.pr, facts, grant)
                        self.assertEqual(result['merge_sha'], merge)
                        _git(tmp, 'merge-base', '--is-ancestor', lean, result['merge_sha'])
                    else:
                        with self.assertRaisesRegex(WorkspaceError, 'tree or parents'):
                            land._verify_merge(tmp, self.pr, facts, grant)

    def test_paper_only_multica_dispatch_needs_no_lean_ancestor(self):
        self.enable('multica', auto_ready=False)
        self.snapshot['execution_scope']['workflow_config']['mode'] = 'paper_only'
        issue = {k: IDENTITY[k] for k in ('issue_id', 'workspace_id')}
        self.mock(builtin_collaboration, 'binding', {**issue, 'roles': {'maintainer': {'agent_id': DECISION}}})
        self.mock(builtin_collaboration, '_context', (issue, ['multica', 'issue', 'comment']))
        comment = self.mock(builtin_collaboration, '_comment', (DECISION, []))
        offer = self.offer()
        self.assertIn('paper_only (no Lean stage)', offer['clarify']['questions'][0]['question'])
        self.assertIsNone(offer['lean_head_sha'])
        self.grant()
        result = self.run_tool(land=True)
        self.assertEqual(result['state'], 'maintainer_requested')
        body = comment.call_args.args[-2]
        self.assertIn('paper_only (no Lean stage)', body)
        self.assertNotIn('Lean ancestor:', body)
        self.assertIn('the exact target is an ancestor', body)
        self.ready.assert_not_called()

    def test_multica_dispatch_is_scoped_deduplicated_and_not_merge_evidence(self):
        self.enable('multica', auto_ready=False)
        issue = {k: IDENTITY[k] for k in ('issue_id', 'workspace_id')}
        self.mock(builtin_collaboration, 'binding', {**issue, 'roles': {'maintainer': {'agent_id': DECISION}}})
        self.mock(builtin_collaboration, '_context', (issue, ['multica', 'issue', 'comment']))
        comment = self.mock(builtin_collaboration, '_comment', None)

        def dispatch(*args):
            args[-1](reserve=True, write_key='multica-maintainer:' + HEAD)
            self.snapshot['decisions'].append(dict(kind='delivery_write_intent', tool_name=land.LAND,
                                                  write_key='multica-maintainer:' + HEAD,
                                                  approval_call_id='offer', **self.claim))
            return DECISION, []

        comment.side_effect = dispatch
        self.offer()
        self.grant()
        result = self.run_tool(land=True)
        self.assertEqual(result['state'], 'maintainer_requested')
        self.assertFalse(result['ready'])
        self.assertEqual(result['maintainer_id'], DECISION)
        for text in (HEAD, BASE, TREE, LEAN, REVIEW_INTERACTION, IDENTITY['attachment_id'], 'expires at', 'Do not change Draft'):
            self.assertIn(text, comment.call_args.args[-2])
        self.assertEqual(self.run_tool(land=True)['state'], 'paper_landing_unconfirmed')
        comment.assert_called_once()
        self.ready.assert_not_called()
        self.permission.assert_not_called()

    def test_installed_route_native_grant_ready_merge_and_checkout(self):
        self.enable()
        self.pr.update(node_id='PR_17', mergeable=True, mergeable_state='clean')
        with TemporaryDirectory() as tmp:
            profile = Path(tmp).resolve()
            AssetManager(profile).mutate('add', 'math-paper')
            service, user = SessionBinding(profile), Caller('operator', 'route')
            store = service.store
            req = {'workflow_name': 'math-paper'}
            with patch('evolis.run_store.create_workspace', return_value={'repo_dir': '.', 'base_sha': BASE, 'worktree': '.'}):
                default_run = service.run(Caller('default', 'route'), req, CAPABILITIES)['run_id']
                save_override(profile, 'math-paper', {'schema': SCHEMA, 'enable_paper_landing': True,
                                                      'landing_mode': 'direct'})
                run = service.run(user, req, CAPABILITIES)['run_id']
                save_override(profile, 'math-paper', {'schema': SCHEMA, 'enable_paper_landing': False})
                review_only = service.run(Caller('review-only', 'route'), req, CAPABILITIES)['run_id']
            self.assertTrue(land._enabled(store.read(default_run)))
            self.assertNotIn(land.TASK, store.read(review_only)['task_states'])
            initial = store.read(run)
            self.assertEqual(initial['task_states'][land.TASK], 'C')
            self.assertEqual(initial['definition']['tasks'][-1]['rely'], ['review'])
            self.assertTrue(land._enabled(store.read(run)))

            def add(decision, states=None):
                return store.commit(run, expected_revision=store.read(run)['revision'], decision=decision,
                                    task_states=states or {})

            paused = store.set_execution(run, allowed=False)
            generation = paused['revision']
            store.set_execution(run, allowed=True)
            for row in self.snapshot['decisions'][2:]:
                add({**row, 'stop_revision': generation} if 'stop_revision' in row else row)
            add({'kind': 'fixture'}, {**dict.fromkeys(('intake', 'plan', 'lean', 'writer', 'pdf-builder', 'review'), 'S'),
                                      land.TASK: 'P'})
            checkout = Checkout(service, BUILTIN_ACCEPTANCE)
            self.assertTrue(checkout.submit(user, land.TASK, 'claim')['accepted'])
            with patch('evolis.task_tools.bound_worktree', return_value=self.cwd):
                def call(**args):
                    return dispatch_task_tool(service, user, land.TASK, land.LAND, args)

                offer = call(request_approval=True)
                self.assertFalse(checkout.submit(user, land.TASK, 'success', {'call_id': offer['call_id']})['accepted'])
                self.assertIn('error', call(land=True))
                current = store.read(run)
                claim = current['control']['claims'][land.TASK]['claim_id']
                form = offer['clarify']['questions'][0]
                waiting = begin_interaction(store, run, expected_revision=current['revision'], task_name=land.TASK,
                                            claim_id=claim, turn_id='turn', call_id='form', mode='question',
                                            reason='Exact paper landing', questions=[dict(kind='single_select', **form)])
                self.assertEqual(waiting['decisions'][-1]['development_approval_call'], offer['call_id'])
                resolve_interaction(store, run, expected_revision=waiting['revision'], claim_id=claim,
                                    interaction_id=waiting['decisions'][-1]['interaction_id'], source='hermes',
                                    answers=[builtin_pipeline.APPROVE])
                self.permission.return_value = False
                self.assertIn('not permitted', call(land=True)['error'])
                self.ready.assert_not_called()
                self.permission.return_value = True
                self.ready.side_effect = lambda *_: self.pr.update(draft=False)
                self.assertEqual(call(land=True)['state'], 'github_checks_pending_or_blocked')
                self.ready.assert_called_once_with(self.cwd, 'PR_17')
                self.pr['mergeable_state'] = 'blocked'
                self.assertEqual(call(land=True)['state'], 'github_checks_pending_or_blocked')
                self.write.assert_not_called()
                self.pr['mergeable_state'] = 'clean'

                def merge(*args, **kwargs):
                    self.assertEqual(args[0][-3:], [f'repos/{REPO}/pulls/17/merge', '--input', '-'])
                    self.assertEqual(json.loads(kwargs['data']), {'sha': HEAD, 'merge_method': 'merge'})
                    self.pr.update(merged=True, state='closed', merge_commit_sha=MERGE,
                                   merged_at=datetime.fromtimestamp(NOW, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'))
                    raise WorkspaceError('response lost')

                self.expects_merge = True
                self.write.side_effect = merge
                self.assertEqual(call(land=True)['error'], 'response lost')
                with patch.object(land.landing, 'read_landing', side_effect=lambda *a, **kw: dict(
                        a[2], ready=True, merge_sha=MERGE, target_sha=MERGE)) as verify:
                    receipt = call()
                self.assertEqual(verify.call_args.kwargs, {'methods': ('merge',), 'expected_tree': TREE})
                self.assertEqual(receipt['state'], 'paper_landing_verified')
                self.assertTrue(checkout.submit(user, land.TASK, 'success', {'call_id': receipt['call_id']})['accepted'])
                self.assertEqual(store.read(run)['task_states'][land.TASK], 'S')
                self.write.assert_called_once()
                intents = [row for row in store.read(run)['decisions'] if row['kind'] == 'delivery_write_intent']
                self.assertEqual([row['write_key'] for row in intents], ['ready:' + HEAD, 'merge:' + HEAD])
                self.assertEqual({row['approval_call_id'] for row in intents}, {offer['call_id']})
