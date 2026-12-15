"""A real Git assembly for each member and native waits with simulated GitHub I/O."""

from unittest import TestCase
from unittest.mock import Mock

import test_train_baseline_await as baseline
from test_merge_train_flow import git

from evolis.connectors.github.pack_dispatch import PackDispatch, staging_branch
from evolis.core.continuation import Continuation
from evolis.train import gate, subset, trigger

__all__: list[str] = []


class SubsetTests(TestCase):
    source_numbers: tuple[int, ...] = (1, 2)

    def setUp(self):
        fx = baseline.BaselineTests('test_response_loss_then_restart_and_readback')
        fx.source_numbers = self.source_numbers
        self.addCleanup(fx.doCleanups)
        fx.setUp()
        self.fx = fx
        self.case = fx.case
        self.invoke = fx.invoke
        self.sent = []
        self.rid = int(fx.response['workflow_run_id'])
        self.case.host.pack_baseline = fx.port
        self.case.read_path = fx.read
        fx.port.dispatch.side_effect = self.send_base
        if self.invoke(subset.PREPARE).get('error') != 'passing_baseline_read_required':
            self.fail('Skipped baseline')
        reply = self.invoke()
        if reply.get('task_state') != 'Q':
            self.fail(reply)
        self.wake(gate.BASE_READ)
        if not self.invoke(gate.BASE_READ).get('baseline_passed'):
            self.fail('Expected passing base')
        self.case.read_path = self.read

    def send_base(self, _plan, _path, _body, authorize):
        authorize(resume_write=True)
        return self.fx.response

    def wake(self, read_tool):
        case = self.case
        case.host.sweep()
        case.deliver.assert_called_once()
        token = case.deliver.call_args.args[0]
        wake = Continuation(case.service, case.deliver).consume(case.caller, f'probe-{self.rid}', token)
        case.deliver.reset_mock()
        if not wake or read_tool not in wake['context'] or self.fx.call not in wake['context']:
            self.fail(wake)
        if read_tool == trigger.SUB_READ and self.plan['probe_id'] not in wake['context']:
            self.fail(wake)

    def request(self, path, *, body=None):
        repo = self.case.original['repository']
        key = path.removeprefix('repos/' + repo + '/')
        if key == 'actions/workflows/pack.yml':
            return dict(path='.github/workflows/pack.yml', state='active', id=78)
        if key == 'actions/workflows/78/runs?per_page=1':
            return dict(total_count=1, workflow_runs=[dict(id=self.rid)])
        if key == 'actions/workflows/78/dispatches' and body:
            intent = self.case.read_run()['decisions'][-1]
            if (intent['kind'] != 'delivery_write_intent' or intent['tool_name'] != trigger.SUB_START
                    or intent['write_key'] != 'pack:' + self.plan['trigger_id'] or body['ref'] != self.branch):
                self.fail(intent)
            self.sent.append(body['ref'])
            self.rid += 1
            self.response = dict(workflow_run_id=self.rid,
                                 run_url=f'https://api.github.com/repos/{repo}/actions/runs/{self.rid}',
                                 html_url=f'https://github.com/{repo}/actions/runs/{self.rid}')
            if len(self.sent) == 1:
                raise TimeoutError
            return self.response
        return self.read(key)

    def read(self, key):
        head = self.plan['head_sha']
        if key == 'branches/' + self.branch:
            return dict(name=self.branch, protected=True, commit={'sha': head})
        if key == 'git/ref/heads/develop':
            return dict(ref='refs/heads/develop', object=dict(type='commit', sha=self.plan['base_sha']))
        if key == 'git/ref/heads/' + self.branch:
            return dict(ref='refs/heads/' + self.branch, object=dict(type='commit', sha=head))
        if key == 'git/commits/' + head:
            return dict(sha=head, tree={'sha': git(self.case.repo, 'rev-parse', head + '^{tree}')})
        if key == f'actions/runs/{self.rid}':
            return dict(self.case.run_data, id=self.rid, head_sha=head, head_branch=self.branch,
                        conclusion=self.conclusion, display_title='Evolis Pack: ' + self.plan['trigger_id'],
                        created_at='1970-01-01T00:05:00Z')
        if key == f'actions/runs/{self.rid}/attempts/1/jobs?per_page=100':
            job = dict(self.case.job, id=self.rid + 20, run_id=self.rid, head_sha=head, conclusion=self.conclusion)
            return dict(total_count=1, jobs=[job])
        raise AssertionError(key)

    def run_probe(self, members, conclusion):
        result = self.invoke(subset.PREPARE)
        if 'plan' not in result:
            self.fail(result)
        self.plan = plan = result['plan']
        self.branch = staging_branch(plan)
        self.conclusion = conclusion
        if (plan['ordered_source_run_ids'] != members or plan['previous_run_id'] != self.rid
                or not self.branch.startswith(f"pack-probe-{len(members)}-{plan['base_sha']}-")
                or [m['source_run_id'] for m in result['subset_tree']['merges']] != members
                or self.invoke(subset.PREPARE).get('plan') != plan):
            self.fail(result)
        key = plan['probe_id']
        if self.invoke(trigger.SUB_START, probe_id=key).get('error') != 'pack_dispatch_not_authorized':
            self.fail('Inherited baseline grant')
        lookup = Mock()
        self.case.host.pack_subset = PackDispatch(self.request, lambda p, ref: p == plan and ref == self.branch, lookup)
        reply = self.invoke(trigger.SUB_START, probe_id=key)
        if len(self.sent) == 1:
            if reply.get('error') != 'pack_dispatch_reconcile_required':
                self.fail(reply)
            lookup.return_value = self.response
            reply = self.invoke(trigger.SUB_START, probe_id=key)
            lookup.assert_called_once()
        if reply.get('task_state') != 'Q':
            self.fail(reply)
        self.case.host.pack_subset = None
        self.wake(trigger.SUB_READ)
        report = self.invoke(trigger.SUB_READ, probe_id=key)
        if ('progress' not in report or report['ready'] or report['dispatchable'] or report['ejection_authorized']
                or report['subset']['await_id'] != reply['operation_id']
                or report['subset']['triage'] != 'subset_only'):
            self.fail(report)
        return report

    def test_singleton_failure_and_exact_green_remainder(self):
        ids = self.case.ids
        if ('error' not in self.invoke(subset.PREPARE, head_sha=self.case.base)
                or 'error' not in self.invoke(trigger.SUB_START, probe_id='f' * 64)):
            self.fail('Injected comparison')
        first = self.run_probe(ids[:1], 'failure')
        if first['progress']['candidate'] or first['progress']['next_probe']['ordered_source_run_ids'] != ids[1:]:
            self.fail(first)
        last = self.run_probe(ids[1:], 'success')
        if (last['progress'] != dict(candidate=ids[0], next_probe=None, blocked_by=None)
                or len(set(self.sent)) != len(ids) or len(self.sent) != len(ids)
                or self.invoke(subset.PREPARE).get('error') != 'comparison_closed'
                or self.invoke(trigger.SUB_READ, probe_id=first['probe_id']).get('subset') != first['subset']):
            self.fail(last)
        self.case.check_blocked()
        path = self.case.root / 'evolis' / 'train' / 'assembly' / ('probe-' + first['probe_id'])
        (path / 'unexpected').write_text('dirty', encoding='utf-8')
        if 'error' not in self.invoke(trigger.SUB_READ, probe_id=last['probe_id']):
            self.fail('A changed earlier tree was ignored')
