"""Plan one exact GitHub Actions check in an isolated native Pack; never send it."""

import json
from pathlib import Path

import test_train_pack_gate as base

from evolis.connectors.git.train_policy import pinned_blob
from evolis.connectors.git.workspace import WorkspaceError
from evolis.core.task_tools import dispatch_task_tool, preflight_task_tool
from evolis.train import cancellation, intake
from evolis.train.graph import digest

__all__: list[str] = []

_PLAN = 'train_pack_gate_plan'
_POLICY = '.evolis/train-ci.json'
_WORKFLOW = '.github/workflows/pack.yml'
_CONFIG = dict(provider='github_actions', provider_workflow='pack.yml', required_checks=['integration'])
_YAML = """name: Pack
run-name: 'Evolis Pack: ${{ inputs.trigger_id }}'
on:
  workflow_dispatch:
    inputs:
      trigger_id: {type: string, required: true}
permissions: {contents: read}
jobs:
  integration:
    runs-on: ubuntu-latest
    steps: [{run: 'python -m unittest'}]
"""


class PlanFixture(base.fixture.base.PackFixture):
    key: str
    path: Path
    assembly: dict
    seed = base.GateTests.seed
    begin_pack = base.GateTests.begin_pack
    invoke = base.GateTests.invoke
    accept = base.GateTests.accept
    finish = base.GateTests.finish
    prepare = base.GateTests.prepare
    gate = base.GateTests.gate

    def setUp(self):
        super().setUp()
        tags = base.patch('evolis.connectors.github.merge_train.GitHubTrainVcs.fixed_tags', return_value=frozenset())
        tags.start()
        self.addCleanup(tags.stop)
        self.caller = base.fixture.Caller(base.uuid4().hex, base.uuid4().hex)
        self.service = base.fixture.SessionBinding(self.root)
        self.checkout = base.fixture.Checkout(self.service, base.fixture.BUILTIN_ACCEPTANCE)

    def configure(self, config=None, workflow=_YAML):
        for name, text in ((_POLICY, json.dumps(config or _CONFIG)), (_WORKFLOW, workflow)):
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            base.fixture.base.flow.TrainScenario.commit_file(self.repo, name, text)

    def plan(self, **extra):
        args = {'assembly_call_id': self.assembly['call_id'], **extra}
        return dispatch_task_tool(self.service, self.caller, 'pack-gate', _PLAN, args)


class ActionsPlanTests(PlanFixture):
    def test_only_native_gate_can_prepare(self):
        if not preflight_task_tool(intake.WORKFLOW, 'pack-intake', _PLAN, None):
            self.fail('Plan allowed outside native gate')
        if preflight_task_tool(intake.WORKFLOW, 'pack-gate', _PLAN, None):
            self.fail('Missing native plan route')

    def check_local_only(self):
        history = self.service.store.read(self.key)['decisions']
        external = {'delivery_write_intent', 'external_operation_started', 'await_operation'}
        if any(d['kind'] in external for d in history):
            self.fail('Local plan created a real write or wait')

    def test_exact_plan_is_replayable_but_never_authorizes_checkout(self):
        self.configure()
        old = self.prepare(conflict=False)
        for args in ({'assembly_call_id': old}, {'trigger_epoch': 5}, {'required_checks': []}, {'ready': True}):
            if 'error' not in self.plan(**args):
                self.fail('Caller may not select CI inputs')
        view = self.fleet.storage.snapshot()
        refs = base.fixture.base.flow.git(self.repo, 'show-ref')
        result = self.plan()
        plan = result['plan']
        record = self.assembly['assembly']
        if result['ready'] is not False or result['triggered'] is not False or self.finish(result):
            self.fail('A plan must not start Actions or unlock the gate')
        if plan['assembly_digest'] != digest(record) or plan['required_checks'] != ['integration']:
            self.fail(plan)
        if any(plan[k] != record[k] for k in ('head_sha', 'tree_sha', 'base_sha', 'operation_id', 'selection_digest')):
            self.fail('Wrong candidate')
        if plan['trigger_id'] != digest({k: v for k, v in plan.items() if k != 'trigger_id'}):
            self.fail('Trigger ID did not bind the whole plan')
        self.service = base.fixture.SessionBinding(self.root)
        if self.plan()['plan'] != plan or self.gate().get('error') != 'actions_receipt_required':
            self.fail('Retry changed identity or credited a plan as CI evidence')
        self.check_local_only()
        if self.fleet.storage.snapshot() != view or base.fixture.base.flow.git(self.repo, 'show-ref') != refs:
            self.fail('Planning changed train state or refs')
        base.fixture.base.flow.TrainScenario.commit_file(self.repo, 'advance', 'new base')
        if 'error' not in self.plan():
            self.fail('Stale plan survived a moved base')

    def test_missing_project_policy_cannot_use_working_copy(self):
        self.prepare(conflict=False)
        for name, text in ((_POLICY, json.dumps(_CONFIG)), (_WORKFLOW, _YAML)):
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / name).write_text(text, encoding='utf-8')
        if self.plan().get('error') != 'pack_ci_policy_missing':
            self.fail('Uncommitted policy was trusted')

    def test_pr_only_workflow_is_not_a_pack_gate(self):
        self.configure(workflow=_YAML.replace('workflow_dispatch:', 'pull_request:'))
        self.prepare(conflict=False)
        if self.plan().get('error') != 'invalid_pack_workflow':
            self.fail('Release PR workflow cannot attest a pack')

    def test_conflict_has_no_plan_or_trigger(self):
        self.configure()
        self.prepare()
        if self.plan().get('error') != 'assembly_not_candidate' or not self.finish(self.gate()):
            self.fail('Conflict must stay on the no-trigger path')

    def test_changed_or_redirected_git_inputs_are_not_policy(self):
        self.configure()
        git = base.fixture.base.flow.git
        commit = base.fixture.base.flow.TrainScenario.commit_file
        target = git(self.repo, 'rev-parse', 'HEAD')
        for path, text in ((_POLICY, '{}'), (_WORKFLOW, 'on: push')):
            head = commit(self.repo, path, text)
            try:
                pinned_blob(self.repo, target, head, path)
            except WorkspaceError as exc:
                if str(exc) != 'pack_ci_policy_changed':
                    raise
            else:
                self.fail(f'Candidate replaced {path}')
        link = self.repo / _POLICY
        link.unlink()
        link.symlink_to('../pyproject.toml')
        git(self.repo, 'add', '--', _POLICY)
        git(self.repo, 'commit', '-m', 'redirect policy')
        head = git(self.repo, 'rev-parse', 'HEAD')
        try:
            pinned_blob(self.repo, head, head, _POLICY)
        except WorkspaceError as exc:
            if str(exc) != 'invalid_pack_policy_file':
                raise
        else:
            self.fail('Symlink is not a policy blob')

    def test_policy_and_job_set_are_closed(self):
        self.configure()
        self.prepare(conflict=False)
        injected = [json.dumps(dict(_CONFIG, **values)) for values in (
            {'timeout_seconds': True}, {'timeout_seconds': 3601}, {'provider_workflow': '../pack.yml'},
            {'required_checks': ['integration', 'integration']}, {'required_checks': ['unknown']}, {'command': 'noop'})]
        injected.append(json.dumps(_CONFIG)[:-1] + ', "provider": "github_actions"}')
        for value in injected:
            with base.patch('evolis.train.actions.pinned_blob', side_effect=[value.encode(), _YAML.encode()]):
                if self.plan().get('error') not in ('invalid_pack_ci_policy', 'invalid_pack_workflow'):
                    self.fail(value)
        for change in ('continue-on-error: true', 'if: false', 'name: another', 'permissions: write-all'):
            raw = _YAML.replace('    runs-on:', f'    {change}\n    runs-on:').encode()
            with base.patch('evolis.train.actions.pinned_blob', side_effect=[json.dumps(_CONFIG).encode(), raw]):
                if self.plan().get('error') != 'invalid_pack_workflow':
                    self.fail(change)


class PlanTailTests(PlanFixture):
    def seed(self):
        super().seed()
        self.configure()
        return base.fixture.base.flow.git(self.repo, 'rev-parse', 'HEAD')

    def test_untriggered_plan_does_not_strand_cancelled_tail(self):
        index, front, self.request = self.behind(deferred=True)
        self.prepare(conflict=False)
        if not self.plan().get('plan') or not cancellation.cancel_run(self.root, self.key)['changed']:
            self.fail('Expected an untriggered plan and a cancelled owner')
        if self.fetch('assembly-tail')['reservation'] is not None or index.current('develop') != front:
            self.fail('Cancellation must release only the quiescent tail')
