import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from evolis import math_workflow as math
from evolis._plugin.ask import Ask
from evolis.asset_install import AssetManager, CAPABILITIES
from evolis.checkout import BUILTIN_ACCEPTANCE, Checkout
from evolis.dashboard_clarify import StaleClarify, clarify_form
from evolis.dashboard_interaction import submit_interaction
from evolis.interaction import StaleInteraction, resolve_interaction
from evolis.session_binding import Caller, SessionBinding
from evolis.workspace import WorkspaceError
from test_math_review_regressions import IDENTITY, receipt, uid


class MathWorkflowTests(unittest.TestCase):
    def test_legacy_pdf_in_paper_only_still_rechecks_lean_files(self):
        snapshot = {'definition': {'id': 'math-paper'},
                    'execution_scope': {'workflow_config': {'mode': 'paper_only'}}}
        plan = {'lean_dir': 'proofs', 'roles': {'pdf-builder': {'agent_id': 'builder'}}}
        pr = {'base': {'sha': 'b' * 40}}
        with (patch.object(math, '_accepted', return_value={'deliverable': {}, 'role_run_id': 'run'}),
              patch.object(math, 'read_candidate', return_value=IDENTITY),
              patch.object(math, '_read_exact_head', return_value=pr),
              patch.object(math, 'require_no_lean_changes') as gate):
            self.assertEqual(math._current_pdf(Path('.'), snapshot, Path('.'), plan), IDENTITY)
            gate.assert_called_once_with(Path('.'), IDENTITY['repository'], pr, 'proofs')

    def test_paper_only_frozen_graph_advances_writer_without_lean(self):
        from evolis.workflow_config import SCHEMA, save_override

        with TemporaryDirectory() as tmp:
            profile = Path(tmp).resolve()
            AssetManager(profile).mutate('add', 'math-paper')
            save_override(profile, 'math-paper', {'schema': SCHEMA, 'mode': 'paper_only'})
            binding = SessionBinding(profile)
            with patch('evolis.run_store.create_workspace', return_value={}):
                run_id = binding.run(Caller('paper-only', 'route'), {'workflow_name': 'math-paper'},
                                     CAPABILITIES)['run_id']
            snapshot = binding.store.read(run_id)
            self.assertEqual(list(snapshot['task_states']),
                             ['intake', 'plan', 'writer', 'pdf-builder', 'review', 'paper-landing'])
            self.assertEqual(snapshot['definition']['tasks'][2]['rely'], ['plan'])
            self.assertIn('paper_only', math._handoff(snapshot, 'writer'))

    def test_dual_review_reuses_verified_links_and_displays_landing_mode(self):
        links = {key: f'https://example.invalid/{key}' for key in math.paper.REVIEW_LINKS}
        candidate = {**IDENTITY, **links, 'base_sha': 'c' * 40,
                     'baseline_attachment_id': 'aaaa0000-0000-4000-8000-000000000000',
                     'redline_attachment_id': IDENTITY['attachment_id']}
        snapshot = {'definition': {'id': 'math-paper'},
                    'control': {'claims': {'review': {'claim_id': 'claim'}}}}
        with (patch.object(math, '_verified_plan', return_value={'reviewer_id': 'reviewer'}),
              patch.object(math.paper, 'require_native_reviewer'),
              patch.object(math, '_current_pdf', return_value=candidate),
              patch.object(math, '_enter_review') as enter,
              patch.object(math, 'review_result', return_value=None)):
            offer = math.execute(Path('.'), snapshot, Path('.'), math.REVIEW, {}, Mock())
            question = offer['evolis_ask']['questions'][0]['question']
            for key, url in links.items():
                self.assertEqual(offer[key], url)
                self.assertIn(url, question)
            self.assertIn('review_only', question)
            self.assertEqual(offer['identity']['baseline_attachment_id'], candidate['baseline_attachment_id'])
            self.assertEqual(offer['identity']['base_sha'], candidate['base_sha'])
            enter.assert_called_once()

    def test_confirm_review_honors_frozen_credentials_for_both_decisions(self):
        ref = 'EVOLIS_GITHUB_TOKEN_FIXTURE'
        snapshot = {'definition': {'id': 'math-paper'},
                    'execution_scope': {'project_context': {'github_token_ref': ref}}}
        for state in ('approved', 'revision_required'):
            with self.subTest(state=state):
                verdict = {'interaction_id': 'native-answer', 'state': state, 'ready': state == 'approved'}
                with (patch.dict(os.environ, {'GH_TOKEN': 'ambient', ref: 'scoped'}, clear=True),
                      patch.object(math, '_current_receipt', return_value=verdict),
                      patch.object(math, 'bound_worktree', return_value=Path('.')),
                      patch.object(math, '_verified_plan', return_value={'reviewer_id': 'fixture'}),
                      patch.object(math.paper, 'require_native_reviewer'),
                      patch.object(math, '_current_pdf', side_effect=lambda *_: math.gh._gh(Path('.'), 'repos/fixture/paper')),
                      patch.object(math, 'review_result', return_value=verdict),
                      patch.object(math.gh.subprocess, 'run',
                                   return_value=Mock(stdout=json.dumps(IDENTITY).encode())) as run):
                    math.confirm_review(Path('.'), snapshot, 'review', 'claim', {'call_id': 'fixture'}, state)
                    self.assertEqual(run.call_args.kwargs['env']['GH_TOKEN'], 'scoped')
                    self.assertNotIn(ref, run.call_args.kwargs['env'])
                    del os.environ[ref]
                    run.reset_mock()
                    with self.assertRaisesRegex(WorkspaceError, 'credential reference is unavailable'):
                        math.confirm_review(Path('.'), snapshot, 'review', 'claim', {'call_id': 'fixture'}, state)
                    run.assert_not_called()

    def test_checkout_persists_revision_and_requires_a_fresh_review_claim(self):
        with TemporaryDirectory() as tmp:
            profile = Path(tmp).resolve()
            AssetManager(profile).mutate('add', 'math-paper')
            binding = SessionBinding(profile)
            caller = Caller('math-test', 'route')
            # The state-transition test uses real storage/Checkout but does not
            # dispatch provider calls or create a remote worktree.
            with patch('evolis.run_store.create_workspace', return_value={}):
                run_id = binding.run(caller, {'workflow_name': 'math-paper'}, CAPABILITIES)['run_id']
            store = binding.store
            initial = store.read(run_id)
            store.commit(run_id, expected_revision=initial['revision'],
                         task_states={'intake': 'S', 'plan': 'S', 'lean': 'S', 'writer': 'S',
                                      'pdf-builder': 'S', 'review': 'P'}, decision={'kind': 'fixture'})
            checkout = Checkout(binding, BUILTIN_ACCEPTANCE)
            self.assertTrue(checkout.submit(caller, 'review', 'claim')['accepted'])
            claimed = store.read(run_id)
            control = claimed['control']
            claim = control['claims']['review']['claim_id']
            bid = control['binding']['binding_id']
            store.commit(run_id, expected_revision=claimed['revision'], task_states={}, decision={
                'kind': 'task_tool_finished', 'task_name': 'review', 'tool_name': math.REVIEW,
                'status': 'ok', 'binding_id': bid, 'claim_id': claim, 'call_id': 'human-revision',
                'result': {'state': 'revision_required', 'restart_roles': ['writer', 'pdf-builder'],
                           'reason': 'Clarify notation.', 'identity': {'pr_number': 42}}})
            with patch.object(math, 'confirm_review') as confirm:
                self.assertTrue(checkout.submit(caller, 'review', 'revise', {'call_id': 'human-revision'})['accepted'])
            self.assertEqual(confirm.call_args.args[-1], 'revision_required')
            revised = store.read(run_id)
            self.assertEqual([revised['task_states'][k] for k in ('lean', 'writer', 'pdf-builder', 'review')],
                             ['S', 'P', 'C', 'C'])
            self.assertNotIn('review', revised['control']['claims'])
            self.assertEqual(revised['decisions'][-1]['metadata']['reason'], 'Clarify notation.')

    def test_bundled_asset_installs_in_disposable_profile(self):
        with TemporaryDirectory() as tmp:
            profile = Path(tmp).resolve()
            assets = AssetManager(profile)
            assets.mutate('add', 'math-paper')
            definition = assets._bundle('math-paper')
            nodes = [(node.id, list(node.rely)) for node in definition.tasks]
            stages = ['intake', 'plan', 'lean', 'writer', 'pdf-builder', 'review', 'paper-landing']
            self.assertEqual(nodes, [(s, stages[i-1:i] if i else []) for i, s in enumerate(stages)])
            self.assertTrue((profile / 'workflow' / 'math-paper.yaml').is_file())
            self.assertEqual(len(list((profile / 'task').glob('*.yaml'))), len(stages))
            self.assertTrue((profile / 'task' / 'math-paper-landing.yaml').is_file())

    def test_only_authenticated_current_revision_restarts_the_affected_roles(self):
        snapshot = {'definition': {'id': 'math-paper'}, 'control': {'binding': {'binding_id': 'owner'}},
                    'decisions': [{'kind': 'task_tool_finished', 'task_name': 'review', 'tool_name': math.REVIEW,
                                   'status': 'ok', 'binding_id': 'owner', 'claim_id': 'claim', 'call_id': 'receipt',
                                   'result': {'state': 'revision_required', 'restart_roles': ['writer', 'pdf-builder'],
                                              'reason': 'Rewrite paragraph.', 'identity': {'pr_number': 42}}}]}
        states, metadata = math.revision(snapshot, 'review', 'claim', {'call_id': 'receipt'})
        self.assertEqual(states, {'writer': 'P', 'pdf-builder': 'C', 'review': 'C'})
        self.assertEqual(metadata['identity'], {'pr_number': 42})
        for claim, receipt in [('old', 'receipt'), ('claim', 'unverified')]:
            with self.assertRaises(WorkspaceError):
                math.revision(snapshot, 'review', claim, {'call_id': receipt})
        snapshot['decisions'][0]['late_after_takeover'] = True
        with self.assertRaises(WorkspaceError):
            math.revision(snapshot, 'review', 'claim', {'call_id': 'receipt'})

    def test_review_moves_only_bound_parent_and_readback_is_idempotent(self):
        plan = {'repository': 'Owner/Paper'}
        snapshot = {'decisions': []}
        issue = {'issue_id': 'parent'}
        command = ['multica', 'issue', 'comment']
        with (patch.object(math, '_context', return_value=(issue, command)),
              patch.object(math, '_issue_row', side_effect=[{'status': 'in_progress'}, {'status': 'in_review'},
                                                          {'status': 'in_review'}]),
              patch.object(math.gh, '_cli') as cli):
            authorize = Mock()
            math._enter_review('profile', snapshot, 'worktree', plan, authorize)
            math._enter_review('profile', snapshot, 'worktree', plan, authorize)
        authorize.assert_called_once_with(reserve=True, write_key='math-review:1')
        cli.assert_called_once_with(['multica', 'issue', 'status', 'parent', 'in_review', '--no-start', '--output', 'json'],
                                    'Multica paper review status', 'worktree')


class NativeReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.profile = Path(tmp.name).resolve()
        AssetManager(self.profile).mutate('add', 'math-paper')
        self.reviewer = uid(5)
        self.config = self.profile / 'evolis' / 'math-paper.json'
        self.config.write_text(json.dumps(dict(reviewer_id=self.reviewer, native_reviewer_id=self.reviewer)))
        self.binding = SessionBinding(self.profile)
        self.caller = Caller('math-review', 'route')
        self.store = self.binding.store
        with patch('evolis.run_store.create_workspace', return_value={}):
            self.run_id = self.binding.run(self.caller, {'workflow_name': 'math-paper'}, CAPABILITIES)['run_id']
        self.store.commit(self.run_id, expected_revision=self.read()['revision'], task_states={
            'intake': 'S', 'plan': 'S', 'lean': 'S', 'writer': 'S', 'pdf-builder': 'S', 'review': 'P'},
            decision={'kind': 'fixture'})
        self.checkout = Checkout(self.binding, BUILTIN_ACCEPTANCE)
        self.assertTrue(self.checkout.submit(self.caller, 'review', 'claim')['accepted'])
        self.claim = self.read()['control']['claims']['review']['claim_id']
        self.bid = self.read()['control']['binding']['binding_id']
        self.start(patch.object(math, '_verified_plan', return_value={'reviewer_id': self.reviewer}))
        self.current_pdf = self.start(patch.object(math, '_current_pdf', return_value=IDENTITY))
        self.start(patch.object(math, '_enter_review'))
        self.start(patch.object(math, 'bound_worktree', return_value='worktree'))

    def start(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def read(self):
        return self.store.read(self.run_id)

    def review(self, call):
        snapshot = self.read()
        outcome = math.execute(self.profile, snapshot, 'worktree', math.REVIEW, {}, Mock())
        row = receipt('review', math.REVIEW, outcome, call=call, claim=self.claim)
        self.store.commit(self.run_id, expected_revision=snapshot['revision'], task_states={},
                          decision={**row, 'binding_id': self.bid})
        return outcome

    def ask(self, form):
        with patch('evolis._plugin.ask.foreground', return_value=None):
            return Ask(self.binding, self.caller, dict(turn_id='turn', call_id='ask'), form)

    def dashboard(self, waiting, **answers):
        wait = waiting['decisions'][-1]
        fields = dict(run_id=self.run_id, revision=str(waiting['revision']), claim_id=self.claim,
                      interaction_id=wait['interaction_id'], **answers)
        return submit_interaction(self.store, self.run_id, {key: [val] for key, val in fields.items()})

    def test_hermes_approval_requires_committed_answer_and_checkout_revalidates(self):
        offer = self.review('offer')
        self.assertEqual(offer['state'], 'in_review')
        self.assertEqual(offer['identity'], IDENTITY)
        self.assertFalse(self.checkout.submit(self.caller, 'review', 'success', {'call_id': 'offer'})['accepted'])
        ask = self.ask(offer['evolis_ask'])
        ask.begin()
        waiting = self.read()
        self.assertEqual(waiting['decisions'][-1]['pdf_review_offer'], 'offer')
        form = ask.native_form()
        raw_response = json.dumps(dict(outcome='submitted', responses=[
            dict(question=q['question'], choices_offered=q.get('choices'),
                 status='answered' if i == 0 else 'skipped', user_response='Approve PDF' if i == 0 else None)
            for i, q in enumerate(form)]))
        self.assertEqual(ask.finish(ask.native_answers(raw_response))['outcome'], 'submitted')
        with self.assertRaises(StaleClarify):
            self.dashboard(waiting, answer_0='Return for revision', answer_1='proof', answer_2='Try again')
        verdict = self.review('decision')
        self.assertEqual(verdict, dict(state='approved', identity=IDENTITY, ready=True,
                                       interaction_id=ask.wait['interaction_id']))
        for field, value in [('attachment_id', uid(6)), ('comment_id', uid(7)), ('head_sha', 'a' * 40),
                             ('pr_number', 43), ('issue_id', uid(8)), ('workspace_id', uid(9)),
                             ('repository', 'owner/other')]:
            with self.subTest(field=field):
                self.current_pdf.return_value = {**IDENTITY, field: value}
                self.assertFalse(self.checkout.submit(self.caller, 'review', 'success', {'call_id': 'decision'})['accepted'])
        self.current_pdf.return_value = IDENTITY
        self.assertTrue(self.checkout.submit(self.caller, 'review', 'success', {'call_id': 'decision'})['accepted'])
        self.assertEqual(self.read()['task_states']['review'], 'S')
        self.assertEqual(math.accepted_native_review(self.read(), offer['reviewer_id']), verdict)

    def test_dashboard_revision_validates_payload_and_routes_checkout(self):
        ask = self.ask(self.review('offer')['evolis_ask'])
        self.assertEqual(ask.run_tool()['outcome'], 'deferred_to_dashboard')
        waiting = self.read()
        html = clarify_form(waiting, 'csrf')
        self.assertIn(IDENTITY['head_sha'], html)
        self.assertIn(IDENTITY['attachment_id'], html)
        self.assertNotIn('name="other_', html)
        self.assertIn('<textarea name="answer_2"', html)
        for fields in (dict(answer_0='Return for revision', answer_1='proof'), dict(answer_0='Other'),
                       dict(answer_0='Approve PDF', answer_1='layout')):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.dashboard(waiting, **fields)
        self.assertEqual(self.read(), waiting)
        result = self.dashboard(waiting, answer_0='Return for revision', answer_1='layout', answer_2='Fix spacing.\nPage 2.')
        self.assertEqual([row['kind'] for row in result['decisions'][-2:]], ['interaction_result', 'continuation_offer'])
        self.assertEqual(result['decisions'][-2]['source'], 'evolis_dashboard')
        with self.assertRaises(StaleInteraction):
            resolve_interaction(self.store, self.run_id, expected_revision=waiting['revision'], claim_id=self.claim,
                                interaction_id=ask.wait['interaction_id'], source='hermes', answers=['Approve PDF', '', ''])
        self.assertEqual(self.review('decision')['state'], 'revision_required')
        self.assertTrue(self.checkout.submit(self.caller, 'review', 'revise', {'call_id': 'decision'})['accepted'])
        revised = self.read()
        self.assertEqual([revised['task_states'][task] for task in ('lean', 'writer', 'pdf-builder', 'review')],
                         ['S', 'P', 'C', 'C'])
        self.assertEqual(revised['decisions'][-1]['metadata']['reason'], 'Fix spacing.\nPage 2.')

    def test_generic_form_cannot_decide_and_rebuilt_pdf_requires_fresh_offer(self):
        offer = self.review('offer')
        fake = self.ask({**offer['evolis_ask'], 'reason': 'This is not the offered form'})
        fake.begin()
        fake.finish(['Approve PDF', '', ''])
        self.assertNotIn('pdf_review_offer', self.read()['decisions'][-1])
        ask = self.ask(self.review('offer2')['evolis_ask'])
        ask.begin()
        self.current_pdf.return_value = {**IDENTITY, 'attachment_id': uid(6)}
        ask.finish(['Approve PDF', '', ''])
        new_offer = self.review('replacement')
        self.assertEqual(new_offer['state'], 'in_review')
        self.assertEqual(new_offer['identity']['attachment_id'], uid(6))
        self.assertIsNone(math.review_result(self.read(), 'review', self.claim, IDENTITY))
        self.assertIsNone(math.review_result(self.read(), 'review', 'wrong-claim', new_offer['identity']))
        with self.assertRaisesRegex(WorkspaceError, 'empty arguments'):
            math.execute(self.profile, self.read(), 'worktree', math.REVIEW, {'decision_comment_id': uid(7)}, Mock())
