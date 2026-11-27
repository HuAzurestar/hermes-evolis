from importlib.resources import files
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from evolis.checkout import BUILTIN_ACCEPTANCE, Checkout
from evolis.run_store import RunStore
from evolis.session_binding import Caller, SessionBinding
from evolis.workflow import CapabilityRegistry


class BundledVerificationTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.profile = root / 'profile'
        self.profile.mkdir()
        source = root / 'fixture'
        source.mkdir()
        subprocess.run(['git', 'init', '-q'], cwd=source, check=True)
        subprocess.run(['git', '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                        'commit', '--allow-empty', '-qm', 'base'], cwd=source, check=True)
        baseline = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=source, text=True).strip()
        (self.profile / '.env').write_text('TEST_REPO_DIR=../fixture\nWORKSPACE_ROOT=../trees\n', encoding='utf-8')
        assets = files('evolis.assets')
        for kind, names in (('workflow', ('verify-only',)), ('task', ('verify-workspace', 'verify-change', 'verify-summary'))):
            dest = self.profile / kind
            dest.mkdir()
            for name in names:
                filename = f'{name}.yaml'
                (dest / filename).write_bytes(assets.joinpath(kind + 's').joinpath(filename).read_bytes())
        self.caller = Caller('fixture-session', 'fixture-route')
        self.binding = SessionBinding(self.profile)
        self.checkout = Checkout(self.binding, BUILTIN_ACCEPTANCE)
        registry = CapabilityRegistry({}, BUILTIN_ACCEPTANCE)
        self.run_id = self.binding.run(self.caller, {'workflow_name': 'verify-only'}, registry)['run_id']
        self.worktree = root / 'trees' / self.run_id
        self.evidence = self.profile / 'evolis' / 'evidence' / self.run_id
        self.evidence.mkdir(parents=True)
        self.assertTrue(self.submit('prepare', 'claim')['accepted'])
        self.assertTrue(self.submit('prepare', 'success', {'workspace': str(self.worktree), 'baseline': baseline})['accepted'])
        self.assertTrue(self.submit('verify', 'claim')['accepted'])
        self.assertEqual(self.states(), {'prepare': 'S', 'verify': 'R', 'summarize': 'C'})

    def submit(self, task, action, metadata=None, evidence=None):
        return self.checkout.submit(self.caller, task, action, metadata, evidence)

    def states(self):
        return RunStore(self.profile).read(self.run_id)['task_states']

    def report(self, exit_code):
        argv = [sys.executable, '-c', f'raise SystemExit({exit_code})']
        result = subprocess.run(argv, cwd=self.worktree, check=False)
        self.assertEqual(result.returncode, exit_code)
        (self.evidence / 'verification.json').write_text(json.dumps({
            'command': subprocess.list2cmdline(argv), 'exit_code': result.returncode,
        }), encoding='utf-8')
        return {'kind': 'file', 'ref': 'verification.json'}

    def test_zero_status_reaches_summary(self):
        submitted = self.submit('verify', 'success', evidence={'verification_report': self.report(0)})
        self.assertTrue(submitted['accepted'])
        self.assertTrue(self.submit('summarize', 'claim')['accepted'])
        (self.evidence / 'summary.txt').write_text('verification.json: exit 0\n', encoding='utf-8')
        self.assertTrue(self.submit('summarize', 'success', evidence={
            'summary': {'kind': 'file', 'ref': 'summary.txt'},
        })['accepted'])
        self.assertEqual(self.states(), dict.fromkeys(('prepare', 'verify', 'summarize'), 'S'))

    def test_nonzero_status_cannot_unlock_summary(self):
        report = self.report(3)
        self.assertFalse(self.submit('verify', 'success', evidence={'verification_report': report})['accepted'])
        self.assertEqual(self.states()['summarize'], 'C')
        self.assertTrue(self.submit('verify', 'fail', evidence={'failure_report': report})['accepted'])
        self.assertEqual(self.states(), {'prepare': 'S', 'verify': 'F', 'summarize': 'C'})
