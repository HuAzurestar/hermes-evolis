"""Exercise live task guidance and same-claim heat decisions without remote writes."""

import json
import unittest

import test_development_landing_await_probe as landing
import test_development_questions as questions

from evolis.core.continuation_handoff import handoff_view
from evolis.workflows.development import builtin_pipeline as pipeline


class HeatGuidance(unittest.TestCase):
    def test_normal_development_and_review_keep_permission_boundaries(self):
        for task in ('develop', 'review'):
            with self.subTest(task=task):
                run = questions.DevelopmentQuestions()
                self.addCleanup(run.doCleanups)
                guide = run.start(task)
                for text in ('不另问 direct', '仅本地', '宿主审批'):
                    if text not in guide:
                        self.fail(f'{task} missing: {text}')
                if 'continuation_hint' in handoff_view(run.read()):
                    self.fail('Normal work mislabeled as waiting')
                run.cont.finish(run.caller, 'normal')
                run.deliver.assert_called_once()
                if any(r['kind'] == 'interaction_wait' for r in run.read()['decisions']):
                    self.fail('Unexpected input before acceptance')

    def test_ready_ci_wait_is_read_only_until_verified_return(self):
        probe = landing.LandingProbe()
        self.addCleanup(probe.doCleanups)
        probe.fixture(next(iter(landing.PINS)))
        fresh = probe.start_ci()
        before = probe.read()
        view = json.loads(probe.service.guide_context(probe.caller) or '{}')
        if (view['state'], view['next'], view['waiting_operation_id']) != ('Q', 'none', probe.key):
            self.fail('Expected passive wait on the original operation')
        hint = view['continuation_hint']
        if '等待外部结果' not in hint or '不重派' not in hint or 'Stalled' in hint:
            self.fail(hint)
        for text in ('不另问 direct', '显式仓库合并授权', '晋级 develop/main 另走独立人工审批'):
            if text not in view['guide']:
                self.fail(f'Landing missing: {text}')
        if probe.read() != before:
            self.fail('Reading the guide changed the Run')
        probe.check_slow_wait()
        probe.deliver.assert_not_called()
        fresh.update(status='completed', conclusion='success')
        probe.now += 21
        probe.host.sweep()
        probe.host.sweep()
        if probe.read()['task_states']['landing'] != 'R' or 'continuation_hint' in handoff_view(probe.read()):
            self.fail('Stale wait after CI returned')
        probe.deliver.assert_called_once()
        probe.merge.assert_not_called()

    def test_current_stall_not_stale_or_stopped(self):
        run = questions.DevelopmentQuestions()
        self.addCleanup(run.doCleanups)
        run.start('review')
        run.block('timeout', 'a' * 64)
        state = run.read()
        hint = handoff_view(state)['continuation_hint']
        if 'Stalled' not in hint or 'a' * 64 in hint:
            self.fail('Expected scoped, sanitized stall')
        state['control']['execution_allowed'] = False
        if 'continuation_hint' in handoff_view(state):
            self.fail('Stopped Run suggested continuation')
        state['control']['execution_allowed'] = True
        state['control']['claims']['review']['claim_id'] = 'replacement'
        if 'continuation_hint' in handoff_view(state):
            self.fail('Old claim leaked its stall')

    def test_legacy_heat_answer_not_offered_again_on_either_route(self):
        for field, decision in [('development_approval', 'approved'), ('development_declined', 'declined')]:
            with self.subTest(field=field):
                scope = dict(task_name='acceptance', binding_id='owner', claim_id='claim')
                facts = dict(ready=True, pr_url='https://github.com/example/demo/pull/1', head_sha='a' * 40,
                             base_sha='b' * 40, policy={'base_branch': 'release-20261203000000-abc'},
                             landing_policy=landing.MODE)
                offer: dict = dict(scope, kind='task_tool_finished', tool_name=pipeline.ACCEPT, call_id='one',
                                   status='ok', result=facts)
                definition = dict(id=pipeline.EVOLIS, tasks=[dict(id='report', task={'tools': [pipeline.REPORT]})])
                state: dict = dict(definition=definition, decisions=[offer],
                                   control={'binding': {'binding_id': 'owner'}})
                args = (state, 'acceptance', 'claim')
                pending = pipeline.pending_approval(*args)
                if pending is None:
                    self.fail('Missing initial offer')
                call, form = pending
                if pipeline.approval_context(*args, [form]) != call:
                    self.fail('Exact initial form rejected')
                if pipeline.approval_context(*args, [dict(form, question='changed')]) is not None:
                    self.fail('Changed form accepted')
                state['decisions'].append(dict(scope, kind='clarify_result', **{field: call}))
                if pipeline.pending_approval(*args) is not None:
                    self.fail('Answered form still pending')
                for legacy in (False, True):
                    reply = pipeline.handoff_approval_answer(*args, include_legacy=legacy)
                    if not reply or (reply['approval_decision'], reply['approval_call_id']) != (decision, call):
                        self.fail('Missing original decision')
                self.check_stale_decision(state, offer)

    def check_stale_decision(self, state, offer):
        args = (state, 'acceptance', 'claim')
        state['control']['stop_revision'] = 9
        if pipeline.handoff_approval_answer(*args, include_legacy=True):
            self.fail('Stale decision after stop')
        state['control'].pop('stop_revision')
        if pipeline.handoff_approval_answer(state, 'acceptance', 'new', include_legacy=True):
            self.fail('Stale decision after claim change')
        offer['late_after_takeover'] = True
        if pipeline.handoff_approval_answer(*args, include_legacy=True):
            self.fail('Late offer after takeover')
