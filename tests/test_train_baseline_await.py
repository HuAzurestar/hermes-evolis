"""One original red Pack and its distinct baseline wait, using only simulated GitHub I/O."""

from unittest import TestCase
from unittest.mock import Mock

import test_train_actions_await as fixture
from test_merge_train_flow import git

from evolis.core.await_engine import AwaitStore
from evolis.core.continuation import Continuation
from evolis.core.task_tools import dispatch_task_tool
from evolis.train import gate, trigger

__all__: list[str] = []


class BaselineTests(TestCase):
    source_numbers: tuple[int, ...] = (1, 2)

    def setUp(self):
        case = fixture.PackAwaitTests('test_red_is_comparison_only')
        case.source_numbers = self.source_numbers
        self.case = case
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.run_data['conclusion'] = case.job['conclusion'] = 'failure'
        self.first = case.arm()
        case.host.sweep()
        case.consume()
        case.deliver.reset_mock()
        red = case.gate()
        if not case.finish(red):
            self.fail('Red not accepted')
        self.call = red['call_id']
        self.report = case.diagnose(red, green=False)['diagnosis']
        self.conclusion = 'success'
        self.port = Mock()
        self.port.prepare.side_effect = self.prepare
        self.port.get.side_effect = self.read
        self.port.dispatch.side_effect = self.send
        self.response = {k: v.replace('/805', '/806') if isinstance(v, str) else 806 for k, v in case.response.items()}

    def invoke(self, tool=gate.BASE_START, **extra):
        case = self.case
        return dispatch_task_tool(case.service, case.caller, gate.TRIAGE, tool, {'gate_call_id': self.call, **extra},
                                  external=case.host, turn_id='diagnostic')

    def prepare(self, plan, branch):
        base = self.case.original['base_sha']
        self.plan = plan
        self.branch = branch
        if (plan['head_sha'] != base or plan['tree_sha'] != git(self.case.repo, 'rev-parse', base + '^{tree}')
                or plan['original_trigger_id'] != self.case.trigger or plan['original_trigger_id'] == plan['trigger_id']
                or plan['probe_id'] != self.report['comparison_plan']['probes'][0]['probe_id']
                or branch != f"pack-probe-0-{base}-{plan['trigger_id']}"):
            self.fail(plan)
        return dict(trigger_id=plan['trigger_id'], branch=branch, head_sha=base, workflow_id=78, after_run_id=805)

    def send(self, plan, path, body, authorize):
        authorize()
        intent = self.case.read_run()['decisions'][-1]
        if (intent['kind'] != 'delivery_write_intent' or intent['tool_name'] != gate.BASE_START
                or intent['pack_scope']['trigger_id'] != plan['trigger_id'] or body['ref'] != self.branch
                or not path.endswith('/78/dispatches')):
            self.fail(intent)
        raise TimeoutError

    def read(self, key):
        case = self.case
        base = self.plan['base_sha']
        if key == 'branches/' + self.branch:
            return dict(name=self.branch, protected=True, commit={'sha': base})
        if key in ('git/ref/heads/develop', 'git/ref/heads/' + self.branch):
            return dict(ref=key.replace('git/ref/', 'refs/'), object=dict(type='commit', sha=base))
        if key == 'git/commits/' + base:
            return dict(sha=base, tree={'sha': self.plan['tree_sha']})
        if key == 'actions/runs/806':
            return dict(case.run_data, id=806, head_sha=base, head_branch=self.branch, conclusion=self.conclusion,
                        display_title='Evolis Pack: ' + self.plan['trigger_id'], created_at='1970-01-01T00:05:00Z')
        if key == 'actions/runs/806/attempts/1/jobs?per_page=100':
            job = dict(case.job, id=813, run_id=806, head_sha=base, conclusion=self.conclusion)
            return dict(total_count=1, jobs=[job])
        raise AssertionError(key)

    def test_failed_base_cannot_be_used_to_blame_a_member(self):
        case = self.case
        case.host.pack_baseline = self.port
        self.conclusion = 'failure'
        self.port.dispatch.side_effect = None
        self.port.dispatch.return_value = self.response
        case.read_path = self.read
        reply = self.invoke()
        if reply.get('task_state') != 'Q':
            self.fail(reply)
        case.host.sweep()
        result = self.invoke(gate.BASE_READ)
        if (result.get('baseline_passed') is not False or result['ready'] or result['ejection_authorized']
                or result['baseline']['triage'] != 'baseline_only'
                or result['baseline']['failed_jobs'] != ['integration']):
            self.fail(result)
        case.check_blocked()
        self.port.dispatch.assert_called_once()

    def test_response_loss_then_restart_and_readback(self):
        case = self.case
        if self.invoke().get('error') != 'pack_dispatch_not_authorized':
            self.fail('Original grant reused for probe')
        case.host.pack_baseline = self.port
        if 'error' not in self.invoke(head_sha=self.case.original['base_sha']):
            self.fail('Caller supplied baseline')
        if self.invoke().get('error') != 'pack_dispatch_reconcile_required':
            self.fail('Lost response not fenced')
        self.port.lookup.return_value = case.response
        if 'error' not in self.invoke():
            self.fail('Original run reused')
        self.port.lookup.return_value = self.response
        case.now += 10
        reply = self.invoke()
        if reply.get('task_state') != 'Q' or reply['operation_id'] == self.first['operation_id']:
            self.fail(reply)
        self.port.dispatch.assert_called_once()
        case.port.dispatch.assert_called_once()
        self.restart(reply)

    def restart(self, reply):
        case = self.case
        case.host.close()
        case.host = case.new_host()
        case.read_path = self.read
        case.host.sweep()
        case.deliver.assert_called_once()
        wake = Continuation(case.service, case.deliver).consume(case.caller, 'baseline', case.deliver.call_args.args[0])
        if not wake or gate.BASE_READ not in wake['context'] or self.call not in wake['context']:
            self.fail(wake)
        result = self.invoke(gate.BASE_READ)
        if (not result.get('baseline_passed') or result['ready'] or result['ejection_authorized']
                or result['baseline']['await_id'] != reply['operation_id'] or result['dispatchable']
                or result['baseline']['pin']['actions_run_id'] != self.response['workflow_run_id']):
            self.fail(result)
        state = AwaitStore.for_profile(case.root).read(reply['operation_id'])
        claim = self.report['triage_claim_id']
        if not state.readback or state.spec.scope['claim_id'] != claim or state.spec.kind != trigger.KIND:
            self.fail(state)
        if self.invoke(gate.BASE_READ).get('baseline') != result['baseline'] or 'error' not in self.invoke():
            self.fail('Not replay-safe')
        case.check_blocked()
        self.port.dispatch.assert_called_once()
