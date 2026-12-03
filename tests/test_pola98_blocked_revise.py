import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from legacy_block_fixture import legacy_block
from unittest.mock import patch

import evolis.builtin_pipeline as pipeline
import evolis.release_promotion as promotion
from evolis.checkout import BUILTIN_ACCEPTANCE, Checkout
from legacy_block_fixture import HistoricalClarify
from evolis.clarify import question_contract
from evolis.session_binding import Caller, ControlDenied, SessionBinding
from evolis.workflow import CapabilityRegistry
from evolis.workspace import WorkspaceError


class BlockedRevisionTests(unittest.TestCase):
    def make_run(self, stage, *, workflow='evolis-development'):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        (root / 'workflow').mkdir()
        (root / 'task').mkdir()
        self.stages = (tuple(promotion.STAGES.values()) if workflow == promotion.WORKFLOW else
                       ('intake', 'prepare', 'develop', 'review', 'acceptance', 'landing', 'report'))
        nodes = []
        for i, task in enumerate(self.stages):
            relies = list(self.stages[i - 1:i]) if i else []
            nodes.append(f'  - {{id: {task}, uses: {task}, rely: {json.dumps(relies)}}}\n')
            tools = [{'ref': pipeline.REPORT}] if task == 'report' else []
            (root / 'task' / f'{task}.yaml').write_text(
                f'title: {task}\nguide: fixture\ntools: {json.dumps(tools)}\nacceptance: []\n')
        (root / 'workflow' / f'{workflow}.yaml').write_text(
            f'schema: evolis.workflow/v1\nid: {workflow}\ntasks:\n' + ''.join(nodes))
        self.binding = SessionBinding(root)
        self.checkout = Checkout(self.binding, BUILTIN_ACCEPTANCE)
        self.clarify = HistoricalClarify(self.binding)
        self.caller = Caller('controller', 'route')
        self.stage = stage
        registry = CapabilityRegistry({pipeline.REPORT: lambda: None}, BUILTIN_ACCEPTANCE)
        created = self.binding.store.create(workflow, registry, control={
            'binding': {'session_id': 'controller', 'session_key': 'route', 'binding_id': 'generation'},
            'claims': {}, 'execution_allowed': True,
        })
        self.run_id = created['run_id']
        for task in self.stages[:self.stages.index(stage) + 1]:
            self.checkout.submit(self.caller, task, 'claim')
            if task != stage:
                self.checkout.submit(self.caller, task, 'success', {'head_sha': 'a' * 40})

    def read(self):
        return self.binding.store.read(self.run_id)

    def submit(self, action, metadata=None, evidence=None, **ids):
        if action == 'blocked':
            return legacy_block(self.binding.store, self.run_id, self.stage, action, metadata, **ids)
        return self.checkout.submit(self.caller, self.stage, action, metadata, evidence, **ids)

    def append(self, decision, states=None, control=None):
        return self.binding.store.commit(self.run_id, expected_revision=self.read()['revision'],
                                         task_states=states or {}, decision=decision, control=control)

    def test_review_acceptance_and_landing_abandon_ordinary_blocks_atomically(self):
        for stage in ('review', 'acceptance', 'landing'):
            with self.subTest(stage=stage):
                self.make_run(stage)
                blocker = self.submit('blocked', {'reason': 'candidate is stale'}, call_id='block', turn_id='old')
                before = self.read()
                for action, metadata in [('attempt', {}), ('success', {}), ('claim', {})]:
                    with self.assertRaises(ControlDenied):
                        self.submit(action, metadata)
                ids = {'call_id': 'revise', 'turn_id': 'new'}
                result = self.submit('revise', {'reason': 'replace stale candidate'}, **ids)
                receipt = result['receipt']
                after = self.read()
                self.assertTrue(result['accepted'])
                self.assertEqual(after['revision'], before['revision'] + 1)
                self.assertEqual(after['decisions'][:-1], before['decisions'])
                self.assertEqual((receipt['from'], receipt['to']), ('B', 'C'))
                self.assertEqual(receipt['metadata'], {'reason': 'replace stale candidate'})
                self.assertEqual(receipt['claim_id'], blocker['receipt']['claim_id'])
                self.assertEqual(receipt['superseded_block'], {
                    'kind': 'checkout', 'binding_id': 'generation', 'claim_id': receipt['claim_id'],
                    'call_id': 'block', 'turn_id': 'old', 'reason': 'candidate is stale',
                })
                self.assertEqual(after['control']['claims'], {})
                self.assertEqual(after['task_states'], dict(zip(self.stages, 'SSPCCCC')))
                self.assertEqual(self.submit('revise', {'reason': 'replace stale candidate'}, **ids), result)
                self.assertEqual(self.read(), after)

    def test_pending_approval_form_is_invalidated_without_recording_approval(self):
        self.make_run('acceptance')
        snapshot = self.read()
        old_claim = snapshot['control']['claims']['acceptance']['claim_id']
        facts = {'ready': True, 'pr_url': 'https://github.com/owner/repo/pull/8',
                 'head_sha': 'a' * 40, 'base_sha': 'b' * 40, 'policy': {'base_branch': 'develop'}}
        self.append(dict(kind='task_tool_finished', tool_name=pipeline.ACCEPT, status='ok',
                         claim_id=old_claim, binding_id='generation', call_id='merge-offer', result=facts))
        form = pipeline._approval_form(facts)
        questions = question_contract([{'qid': 'approval', 'question': form['question'],
                                        'choices_offered': form['choices'], 'multi_select': False}])
        owner = self.clarify.capture(self.caller, 'form-turn')
        self.clarify.register(self.caller, 'form-turn', 'form-call', 'form-request', owner, questions, [form])
        self.assertEqual(self.read()['decisions'][-1]['development_approval_call'], 'merge-offer')
        self.clarify.resolved(self.caller, 'form-turn', 'form-call', 'form-request', 'submitted')
        result = self.submit('revise', {'reason': 'live base changed'})
        self.assertEqual(result['receipt']['superseded_block']['request_id'], 'form-request')
        self.assertEqual(result['receipt']['superseded_block']['call_id'], 'form-call')
        self.checkout.submit(self.caller, 'develop', 'claim')
        self.checkout.submit(self.caller, 'develop', 'success', {'head_sha': 'c' * 40})
        self.checkout.submit(self.caller, 'review', 'claim')
        self.checkout.submit(self.caller, 'review', 'success')
        self.submit('claim')
        owner = self.clarify.capture(self.caller, 'new-turn')
        self.clarify.register(self.caller, 'new-turn', 'new-call', 'new-request', owner, questions, [form])
        after = self.read()
        new_claim = after['control']['claims']['acceptance']['claim_id']
        self.assertNotEqual(new_claim, old_claim)
        self.assertEqual(after['task_states']['acceptance'], 'B')
        self.assertIsNone(pipeline.pending_approval(after, 'acceptance', new_claim))
        answer = dict(status='answered', question=form['question'], choices_offered=form['choices'],
                      user_response=pipeline.APPROVE)
        self.clarify.result(self.caller, 'form-turn', 'form-call',
                            json.dumps({'outcome': 'submitted', 'responses': [answer]}), questions)
        self.assertEqual(self.read(), after)
        self.assertFalse(any('development_approval' in row for row in after['decisions']))

    def test_wrong_scope_or_invalid_block_cannot_revise(self):
        self.make_run('review')
        self.submit('blocked', {'reason': 'stale'})
        before = self.read()
        with self.assertRaises(ControlDenied):
            self.checkout.submit(Caller('another-session', 'route'), 'review', 'revise', {'reason': 'new'})
        for metadata, evidence in [({'reason': ' '}, {}), ({'reason': 'new'}, {'file': {}})]:
            with self.assertRaises(ControlDenied):
                self.submit('revise', metadata, evidence)
        self.assertEqual(self.read(), before)
        control = before['control']
        control['binding']['binding_id'] = 'new-generation'
        stale = self.append({'kind': 'fixture'}, control=control)
        with self.assertRaises(ControlDenied):
            self.submit('revise', {'reason': 'new'})
        self.assertEqual(self.read(), stale)
        control['claims']['review']['binding_id'] = 'new-generation'
        missing = self.append({'kind': 'fixture'}, control=control)
        with self.assertRaisesRegex(ControlDenied, 'recorded blocker'):
            self.submit('revise', {'reason': 'new'})
        self.assertEqual(self.read(), missing)

    def test_unsupported_stage_cannot_revise(self):
        self.make_run('develop')
        self.submit('blocked', {'reason': 'not a revisable stage'})
        before = self.read()
        with self.assertRaises(ControlDenied):
            self.submit('revise', {'reason': 'new'})
        self.assertEqual(self.read(), before)

    def test_block_does_not_bypass_landing_write_guard(self):
        self.make_run('landing')
        self.submit('blocked', {'reason': 'write status unknown'})
        before = self.append(dict(kind='delivery_write_intent', tool_name=pipeline.LAND,
                                  write_key='merge:' + 'a' * 40))
        with self.assertRaisesRegex(ControlDenied, 'outstanding merge'):
            self.submit('revise', {'reason': 'replace candidate'})
        self.assertEqual(self.read(), before)

    def test_blocked_promotion_uses_existing_candidate_checks(self):
        self.make_run('land-promote', workflow=promotion.WORKFLOW)
        self.submit('blocked', {'reason': 'base moved'})
        before = self.read()
        prior = {'head_sha': 'a' * 40, 'pr_number': 7}
        with (patch('evolis.checkout.bound_worktree', return_value=Path('/fixture')),
              patch.object(promotion, 'prior', return_value=prior),
              patch.object(promotion, '_origin'),
              patch.object(promotion, 'pr_facts', return_value={'state': 'closed', 'merged': True}) as remote):
            with self.assertRaisesRegex(WorkspaceError, 'previous PR is merged'):
                self.submit('revise', {'reason': 'refresh base'})
            self.assertEqual(self.read(), before)
            remote.return_value = {'state': 'open', 'merged': False}
            uncertain = {**before, 'decisions': [*before['decisions'], {
                'kind': 'delivery_write_intent', 'tool_name': promotion.LAND, 'write_key': 'merge:' + 'a' * 40,
            }]}
            remote.reset_mock()
            with patch.object(self.binding, 'bound_run', return_value=uncertain):
                with self.assertRaisesRegex(WorkspaceError, 'outstanding merge'):
                    self.submit('revise', {'reason': 'refresh base'})
            remote.assert_not_called()
            self.assertEqual(self.read(), before)
            result = self.submit('revise', {'reason': 'refresh base'})
        self.assertEqual(result['receipt']['promotion_revision'], prior)
        self.assertEqual(result['receipt']['superseded_block']['reason'], 'base moved')
        self.assertEqual(self.read()['task_states'], dict(zip(self.stages, 'SPCC')))
        self.assertEqual(self.read()['control']['claims'], {})


if __name__ == '__main__':
    unittest.main()
