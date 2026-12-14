"""Isolated native Runs; only provider receipts and interaction outcomes are fixtures."""

from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

import test_builtin_development as fixtures

from evolis.core.assets.asset_install import CAPABILITIES, AssetManager
from evolis.core.continuation import Continuation
from evolis.core.interaction import begin_interaction, resolve_interaction
from evolis.core.session_binding import Caller
from evolis.core.workflow_registry import WorkflowHooks, WorkflowRegistry

_PREPARE = 'evolis_bundled_prepare'
_LAND = 'evolis_land_promote'
_LINK = {'trace': {'kind': 'url', 'ref': 'https://example.org/audit'}}


class MaterialTests(fixtures._DevelopmentFixture):
    def begin(self, task='prepare'):
        workflow = 'evolis-release-promote' if task == 'land-promote' else 'generic-pr-development'
        AssetManager(self.profile, package_version='fixture').mutate('add', workflow)
        owner = dict(session_id=self.caller.session_id, session_key=self.caller.session_key, binding_id='fixture')
        snap = self.binding.store.create(workflow, CAPABILITIES,
                                         control={'binding': owner, 'execution_allowed': True, 'claims': {}})
        self.run_id = snap['run_id']
        # Seed only the predecessor boundary, then claim and adjudicate with the actual Task definition.
        prior = {}
        for node in snap['definition']['tasks']:
            if node['id'] == task:
                break
            prior[node['id']] = 'S'
        if prior:
            self.binding.store.commit(self.run_id, expected_revision=0, task_states={**prior, task: 'P'},
                                      decision={'kind': 'fixture_boundary'})
        self.deliver = Mock(return_value=True)
        self.cont = Continuation(self.binding, self.deliver)
        self.claim(task)

    def claim(self, task):
        self.task = task
        receipt = self.submit(task, 'claim')['receipt']
        self.scope = {key: receipt[key] for key in ('task_name', 'claim_id', 'binding_id')}

    def read(self):
        return self.binding.store.read(self.run_id)

    def append(self, kind, *, state='R', **fields):
        self.binding.store.commit(self.run_id, expected_revision=self.read()['revision'],
                                  task_states={self.task: state}, decision={**self.scope, 'kind': kind, **fields})

    def finish_tool(self, call='current', tool=_PREPARE, **result):
        self.append('task_tool_finished', tool_name=tool, call_id=call, status='ok', result={'ready': True, **result})

    def record(self, call='current', evidence=None, *, metadata=None):
        self.data = {'call_id': call} if metadata is None else metadata
        self.refs = evidence or _LINK
        self.assertTrue(self.checkout.record_evidence(self.caller, self.task, self.data, self.refs)['recorded'])

    def plan(self, snapshot=None):
        snap = self.read() if snapshot is None else snapshot
        before = deepcopy(snap)
        candidate, draft = self.cont.recovery.candidate(snap, self.caller, [])
        self.assertEqual(snap, before)
        return (candidate and candidate['action']), draft

    def check_plan(self, expected, snapshot=None):
        action, draft = self.plan(snapshot)
        self.assertEqual(action == 'checkout', expected, action)
        self.assertEqual(draft, {'metadata': self.data, 'evidence': self.refs} if expected else None)

    def adjudicate(self, expected):
        self.check_plan(expected)
        self.submit(self.task, 'success', self.data, self.refs, accepted=expected)
        self.assertEqual(self.read()['task_states'][self.task], 'S' if expected else 'R')

    def test_design_answer_is_audit_only_not_prepare(self):
        self.begin()
        claim = self.scope['claim_id']
        waiting = begin_interaction(self.binding.store, self.run_id, expected_revision=self.read()['revision'],
                                    task_name=self.task, claim_id=claim, call_id='design', turn_id='fixture',
                                    reason='Design', mode='question',
                                    questions=[dict(question='Notes?', kind='text_input')])
        self.assertEqual(self.plan(), (None, None))
        resolve_interaction(self.binding.store, self.run_id, expected_revision=waiting['revision'], claim_id=claim,
                            interaction_id=waiting['decisions'][-1]['interaction_id'], source='hermes', answers=['v02'])
        self.record('design', self.report('detailed_design_v02', {'design': 'fixture'}))
        self.cont.finish(self.caller, 'design-turn')
        token = self.deliver.call_args.args[0]
        text = (self.cont.consume(self.caller, 'next', token) or {})['context']
        self.assertNotIn('with the recorded candidate', text)
        self.adjudicate(False)
        self.assertTrue(any(r['kind'] == 'checkout_evidence' for r in self.read()['decisions']))

    def test_not_ready_does_not_mask_release_wait_or_readback(self):
        self.begin('land-promote')
        self.finish_tool(tool=_LAND, ready=False, state='release_ci_pending_or_failed')
        self.record()
        self.adjudicate(False)
        op: dict = dict(operation_id='release', provider='promotion-release', session_id=self.caller.session_id,
                  started_at='fixture', target={'head_sha': self.base}, origin_turn_id='origin')
        self.append('external_operation_started', state='Q', **op)
        self.assertEqual(self.plan(), (None, None))
        self.cont.finish(self.caller, 'waiting')
        self.deliver.assert_not_called()
        self.append('external_operation_finished', status='finished', delivery_id='a' * 32, **op)
        self.assertEqual(self.plan()[0], 'external_release')
        self.append('task_tool_started', tool_name=_LAND, call_id='readback')
        self.finish_tool('readback', _LAND)
        self.record('readback')
        self.adjudicate(True)

    def test_detached_wake_cannot_restore_over_current_file_checkout(self):
        self.caller = Caller(self.caller.session_id, 'agent:main:local:dm:fixture')
        self.begin('land-promote')
        self.finish_tool(tool=_LAND)
        self.record(evidence=self.report('trace', {'version': 1}))
        op: dict = dict(operation_id='release', provider='promotion-release', session_id=self.caller.session_id,
                        started_at='fixture', target={'head_sha': self.base, 'kind': 'release_ready_ci'},
                        origin_turn_id='origin')
        self.append('external_operation_started', state='Q', **op)
        self.binding.finalize_session(self.caller.session_id, reason='tui_close')
        self.append('external_operation_finished', status='finished', delivery_id='b' * 32,
                    result={'outcome': 'passed'}, **op)
        before = self.read()
        self.assertTrue(before['control']['session_ended']['local_wake'])
        message = '[Evolis continuation:' + 'b' * 32 + ']'
        self.assertEqual((self.cont.consume(self.caller, 'wake', message) or {})['action'], 'block')
        self.assertEqual(self.read(), before)
        self.report('trace', {'version': 2})
        self.assertIn('accepted continuation', (self.cont.consume(self.caller, 'eligible', message) or {})['context'])
        self.assertNotIn('session_ended', self.read()['control'])

    def test_identical_early_proposal_does_not_shadow_later_evidence(self):
        self.begin()
        self.record()
        self.finish_tool()
        self.record()
        snap = self.read()
        snap['decisions'][-3] = deepcopy(snap['decisions'][-1])
        self.check_plan(True, snap)

    def test_custom_success_gate_is_not_bypassed_or_executed_during_planning(self):
        self.begin()
        self.finish_tool()
        self.record()
        self.check_plan(True)
        gate = Mock(return_value=['requires explicit verification'])
        registry = WorkflowRegistry()
        registry.register(self.read()['definition']['id'], WorkflowHooks(success_gate=gate))
        self.binding.registry = registry
        self.cont = Continuation(self.binding, self.deliver)
        self.check_plan(False)
        gate.assert_not_called()

    def test_latest_receipt_and_scope_fences(self):
        self.begin()
        self.finish_tool()
        self.record()
        self.check_plan(True)
        for index in (-1, -2):
            for key, value in (('task_name', 'other'), ('claim_id', 'old'), ('binding_id', 'old'),
                               ('late_after_stop', True), ('late_after_takeover', True), ('stop_revision', 1)):
                with self.subTest(index=index, field=key):
                    snap = self.read()
                    snap['decisions'][index][key] = value
                    self.check_plan(False, snap)
        snap = self.read()
        node = next(node for node in snap['definition']['tasks'] if node['id'] == self.task)
        node['task']['tools'] = [_LAND]
        self.check_plan(False, snap)
        snap = self.read()
        snap['control']['stop_revision'] = snap['revision'] - 1
        self.check_plan(False, snap)
        self.cont.finish(self.caller, 'initial')
        token = self.deliver.call_args.args[0]
        self.finish_tool('later', ready=False)
        self.check_plan(False)
        self.assertEqual((self.cont.consume(self.caller, 'later', token) or {})['action'], 'block')
        self.finish_tool('replacement')
        self.check_plan(False)
        self.record('replacement')
        self.adjudicate(True)

    def test_wrong_tool_and_newer_invalid_evidence_do_not_revive_ready(self):
        self.begin()
        self.finish_tool()
        self.record()
        self.finish_tool('other', _LAND)
        self.record('other')
        self.adjudicate(False)

    def test_ready_handoff_requires_exact_native_approval_and_unchanged_bytes(self):
        self.begin('acceptance')
        facts = {'head_sha': self.base, 'pr_url': 'https://example.org/pr/1'}
        self.finish_tool(tool='evolis_development_handoff', **facts)
        plan = dict(facts, features='fixture', test_method='fixture', test_environment='isolated')
        self.record(evidence=self.report('validation_plan', plan))
        self.check_plan(False)
        self.append('interaction_result', development_approval='old')
        self.check_plan(False)
        self.append('interaction_result', development_approval='current')
        self.check_plan(True)
        self.append('interaction_result', development_declined='current')
        self.check_plan(False)
        self.append('interaction_result', development_approval='current')
        self.check_plan(True)
        self.report('validation_plan', dict(plan, features='different'))
        self.check_plan(False)
        self.record(evidence=self.refs)
        self.adjudicate(True)

    def test_pending_file_drift_is_not_a_second_wake_or_a_consumable_token(self):
        self.begin()
        self.finish_tool()
        self.record(evidence=self.report('trace', {'revision': 1}))
        self.cont.finish(self.caller, 'initial')
        token = self.deliver.call_args.args[0]
        self.report('trace', {'revision': 2})
        self.check_plan(False)
        self.cont.finish(self.caller, 'unstaged')
        self.deliver.assert_called_once()
        self.assertEqual((self.cont.consume(self.caller, 'stale', token) or {})['action'], 'block')
        self.record(evidence=self.refs)
        self.cont.finish(self.caller, 'restaged')
        self.assertEqual(self.deliver.call_count, 2)
        self.adjudicate(True)

    def test_same_reference_new_call_cannot_consume_old_offer(self):
        self.begin()
        self.finish_tool()
        self.record()
        self.cont.finish(self.caller, 'before')
        token = self.deliver.call_args.args[0]
        self.finish_tool('new')
        self.record('new')
        self.check_plan(True)
        self.assertEqual((self.cont.consume(self.caller, 'after', token) or {})['action'], 'block')

    def test_post_stop_receipt_position_and_pending_replacement(self):
        self.begin()
        self.finish_tool()
        self.record()
        snap = self.read()
        # Native checkout_evidence and ordinary tool receipts omit stop_revision.
        snap['control']['stop_revision'] = snap['revision'] - 2
        self.check_plan(True, snap)
        self.append('task_tool_started', tool_name=_PREPARE, call_id='new')
        self.check_plan(False)
        self.append('task_tool_finished', tool_name=_PREPARE, call_id='new', status='error')
        self.check_plan(False)

    def test_new_progress_attempt_cannot_resurrect_an_old_offer(self):
        self.begin()
        self.finish_tool()
        self.record()
        self.submit('prepare', 'attempt', {'status': 'waiting_for_dependencies'}, _LINK)
        self.check_plan(False)

    def test_direct_intake_attempt_has_no_stage_receipt(self):
        self.begin('intake')
        self.data, self.refs = {'work_content': 'fixture'}, _LINK
        self.submit('intake', 'attempt', self.data, self.refs)
        self.adjudicate(True)

    def test_develop_is_bound_to_real_head_not_call_id(self):
        self.begin()
        cwd = Path(self.read()['workspace']['worktree'])
        fixtures.git(cwd, 'switch', '-qc', 'work-fixture')
        self.finish_tool(branch='work-fixture', base_sha=self.base)
        self.submit('prepare', 'success', {'call_id': 'current'})
        self.claim('develop')
        fixtures.git(cwd, 'commit', '-qm', 'work', '--allow-empty')
        head = fixtures.git(cwd, 'rev-parse', 'HEAD')
        report = {'head_sha': head, 'exit_code': 0, 'command': 'fixture'}
        self.record(metadata={'head_sha': head}, evidence=self.report('verification_report', report))
        self.check_plan(True)
        self.cont.finish(self.caller, 'develop')
        token = self.deliver.call_args.args[0]
        text = (self.cont.consume(self.caller, 'accepted', token) or {})['context']
        self.assertIn('with the recorded candidate', text)
        fixtures.git(cwd, 'commit', '-qm', 'newer', '--allow-empty')
        self.adjudicate(False)
