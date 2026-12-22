"""Run only the two Pack admission steps on isolated Git graphs. No hosted dispatch."""

import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless

from ruamel.yaml import YAML
from test_merge_train_flow import git

__all__: list[str] = []

_ROOT = Path(__file__).resolve().parents[1]
_WORKFLOW = '.github/workflows/pack-ci.yml'
_POLICY = '.evolis/train-ci.json'
_TRIGGER = 'a' * 64
_PACK = 'refs/heads/pack-' + _TRIGGER


@skipUnless(Path('/bin/bash').is_file(), 'Pack job uses Bash on Ubuntu')
class ProbeWorkflowTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        git(self.repo, 'init', '-q')
        for name in (_WORKFLOW, _POLICY):
            dest = self.repo / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes((_ROOT / name).read_bytes())
        self.base = self.commit('pyproject.toml', 'base')
        git(self.repo, 'update-ref', 'refs/remotes/origin/develop', self.base)
        spec = YAML(typ='safe', pure=True).load((_ROOT / _WORKFLOW).read_bytes())
        steps = spec['jobs']['integration']['steps']
        self.guards = (steps[0], steps[2])

    def commit(self, name, text):
        (self.repo / name).write_text(text, encoding='utf-8')
        git(self.repo, 'add', '--', name, _POLICY, _WORKFLOW)
        git(self.repo, 'commit', '-qm', text)
        return git(self.repo, 'rev-parse', 'HEAD')

    def assemble(self, count, changed=None):
        cursor = self.base
        for index in range(count):
            git(self.repo, 'checkout', '-q', '--detach', self.base)
            source = self.commit(changed or f'change-{index}', f'source-{index}')
            git(self.repo, 'checkout', '-q', '--detach', cursor)
            git(self.repo, 'merge', '--no-ff', '-m', 'merge', source)
            cursor = git(self.repo, 'rev-parse', 'HEAD')
        return self.commit('pyproject.toml', 'version')

    def probe(self, count):
        return f'refs/heads/pack-probe-{count}-{self.base}-{_TRIGGER}'

    def check(self, ref, head, *, allow=False, **changes):
        output = self.repo / 'env-file'
        output.unlink(missing_ok=True)
        env = dict(PATH=os.defpath, HOME=str(self.repo), GIT_CONFIG_NOSYSTEM='1', GIT_ALLOW_PROTOCOL='file',
                   GITHUB_ENV=str(output), GITHUB_SHA=head, GITHUB_REF=ref, GITHUB_EVENT_NAME='workflow_dispatch',
                   GITHUB_RUN_ATTEMPT='1', TRIGGER_ID=_TRIGGER)
        for step in self.guards:
            if step['env'] != {'TRIGGER_ID': '${{ inputs.trigger_id }}'}:
                self.fail('Trigger not supplied by the workflow input')
            result = subprocess.run(['/bin/bash', '-e'], cwd=self.repo, env={**env, **changes}, input=step['run'],
                                    text=True, capture_output=True, check=False, timeout=15)
            if result.returncode:
                if allow or output.exists():
                    self.fail((ref, result.stderr, result.stdout))
                return
        if not allow or output.read_text() != f'PACK_BASE_SHA={self.base}\n':
            self.fail(ref)

    def test_exact_base_and_epoch_only(self):
        ref = self.probe(0)
        self.check(ref, self.base, allow=True)
        self.check(_PACK, self.base)
        self.check(self.probe(1), self.base)
        self.check(ref, self.base, GITHUB_RUN_ATTEMPT='2')
        self.check(ref, self.base, GITHUB_EVENT_NAME='push')
        self.check(ref, self.base, TRIGGER_ID='b' * 64)
        self.check(ref, self.base, TRIGGER_ID='.*')
        self.check(ref + '-suffix', self.base)
        self.check(ref, 'b' * 40)
        moved = self.commit('update', 'new')
        self.check(ref, moved)
        git(self.repo, 'update-ref', 'refs/remotes/origin/develop', moved)
        self.check(ref, moved)

    def test_probe_size_is_not_pack_authority(self):
        one = self.assemble(1)
        self.check(self.probe(1), one, allow=True)
        self.check(self.probe(0), one)
        self.check(self.probe(2), one)
        self.check(_PACK, one)
        two = self.assemble(2)
        self.check(self.probe(2), two, allow=True)
        self.check(_PACK, two, allow=True)
        self.check(self.probe(1), two)
        three = self.assemble(3)
        self.check(_PACK, three, allow=True)
        self.check(self.probe(3), three)
        self.check(_PACK, self.assemble(4))

    def test_changed_policy_or_workflow_never_yields_a_base(self):
        for name in (_POLICY, _WORKFLOW):
            self.check(self.probe(1), self.assemble(1, name))
