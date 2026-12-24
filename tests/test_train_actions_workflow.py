"""Exercise the repository declarations against an accepted two-car assembly, never the live provider."""

import json
import re
from hashlib import sha256
from pathlib import Path

import test_train_actions_plan as fixture
from ruamel.yaml import YAML

__all__: list[str] = []

_ROOT = Path(__file__).resolve().parents[1]
_POLICY = '.evolis/train-ci.json'
_WORKFLOW = '.github/workflows/pack-ci.yml'


class RepositoryPackTests(fixture.PlanFixture):
    def test_committed_policy_and_dedicated_initial_dispatch_only(self):
        raw = (_ROOT / _POLICY).read_bytes()
        workflow = (_ROOT / _WORKFLOW).read_bytes()
        config = json.loads(raw)
        spec = YAML(typ='safe', pure=True).load(workflow)
        if config['provider_workflow'] != Path(_WORKFLOW).name or spec['permissions'] != {'contents': 'read'}:
            self.fail('Wrong Pack declaration or permissions')
        job = spec['jobs']['integration']
        if job['timeout-minutes'] * 60 >= config['timeout_seconds']:
            self.fail('No time left for terminal readback')
        self.check_steps(job['steps'])
        self.check_guards(job['steps'])
        self.check_native_plan(raw, workflow)

    def check_steps(self, steps):
        for step in steps:
            if 'uses' in step and not re.fullmatch(r'actions/[a-z-]+@[a-f0-9]{40}', step['uses']):
                self.fail('Unpinned action')
            if 'if' in step or 'continue-on-error' in step:
                self.fail('Optional gate step')
        if steps[1]['with'] != {'persist-credentials': False, 'fetch-depth': 0, 'ref': '${{ github.sha }}'}:
            self.fail('Checkout must be exact with full history and no credential persistence')
        if not steps[1]['uses'].startswith('actions/checkout@'):
            self.fail('Candidate was not checked out')
        for needle in ('GITHUB_RUN_ATTEMPT', 'refs/heads/pack-', 'GITHUB_EVENT_NAME'):
            if needle not in steps[0]['run']:
                self.fail(needle)
        for needle in ('refs/remotes/origin/develop', 'GITHUB_SHA', 'PACK_BASE_SHA', _POLICY, _WORKFLOW):
            if needle not in steps[2]['run']:
                self.fail(needle)

    def check_guards(self, steps):
        for step in (steps[0], steps[2]):
            checks = [line for line in step['run'].splitlines() if line.strip().startswith('[[')]
            if not checks or any(not line.endswith('|| exit 1') for line in checks):
                self.fail('Bash conditionals must fail explicitly without relying on errexit')
        commands = '\n'.join(step.get('run', '') for step in steps)
        for required in ('scripts/architecture_guard.py', 'scripts/quality_guard.py', '--select S608 --ignore-noqa',
                         'python -m pytest -n auto --dist worksteal --durations=15 tests',
                         'pnpm check:dashboard', 'pnpm --filter @evolis/pi-extension test'):
            if required not in commands:
                self.fail(required)
        if any(text in commands for text in ('git push', 'release_gate.py', 'release_cd.py', 'gh release')):
            self.fail('Pack cannot substitute a publication or a PR gate')

    def check_native_plan(self, raw, workflow):
        for name, data in ((_POLICY, raw), (_WORKFLOW, workflow)):
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            fixture.base.fixture.base.flow.TrainScenario.commit_file(self.repo, name, data.decode().removesuffix('\n'))
        self.prepare(conflict=False)
        reply = self.plan()
        plan = reply['plan']
        if (plan['policy_sha256'] != sha256(raw).hexdigest() or plan['workflow_sha256'] != sha256(workflow).hexdigest()
                or plan['provider_workflow'] != 'pack-ci.yml' or plan['required_checks'] != ['integration']
                or plan['base_sha'] != self.assembly['assembly']['base_sha'] or reply['triggered'] or reply['ready']):
            self.fail(reply)
        if self.gate().get('error') != 'actions_receipt_required':
            self.fail('Shipping a declaration cannot grant CI credit')
