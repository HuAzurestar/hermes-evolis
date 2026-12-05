import base64
from contextlib import ExitStack
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from evolis import env_secrets as vault


class SecretTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack(); self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(TemporaryDirectory()))
        self.run_id = 'a' * 32
        self.other = 'b' * 32
        self.stack.enter_context(patch.object(vault, '_native_backend', return_value=None))
        self.stack.enter_context(patch.dict(os.environ, EVOLIS_SECRET_MASTER_KEY=base64.urlsafe_b64encode(os.urandom(32)).decode()))

    def save(self, value, scope='run', run=None):
        return vault.store_secrets(self.root, run or self.run_id, [{'name':'GH_TOKEN','scope':scope}], {'GH_TOKEN':value})

    def test_scoped_encrypted_round_trip(self):
        self.save('profile-canary', 'profile')
        receipt = self.save('run-canary')
        path = self.root / 'evolis/secrets.enc.json'
        self.assertNotIn('canary', path.read_text() + json.dumps(receipt))
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(receipt['provided_keys'], ['GH_TOKEN'])
        self.assertEqual(vault.select_secret(self.root, self.run_id, 'GH_TOKEN'), 'run-canary')
        self.assertEqual(vault.select_secret(self.root, self.other, 'GH_TOKEN'), 'profile-canary')
        vault.cleanup_run_secrets(self.root, self.run_id)
        self.assertEqual(vault.select_secret(self.root, self.run_id, 'GH_TOKEN'), 'profile-canary')

    def test_executor_never_accepts_args_or_returns_child_output(self):
        from evolis import secret_executor as exe
        self.save('child-canary')
        child = "import os,sys;print(os.environ['GH_TOKEN']);print(os.environ['GH_TOKEN'],file=sys.stderr);sys.exit(0 if os.environ['GH_TOKEN']=='child-canary' and 'EVOLIS_SECRET_MASTER_KEY' not in os.environ else 1)"
        with patch.dict(exe._CONSUMERS, {exe.GITHUB_CHECK: ('GH_TOKEN', (sys.executable, '-I', '-c', child))}):
            with patch.object(exe.subprocess, 'run', wraps=exe.subprocess.run) as spawn:
                self.assertEqual(exe.execute(self.root, self.run_id, exe.GITHUB_CHECK, {}), {'verified': True})
                for stream in ('stdin', 'stdout', 'stderr'):
                    self.assertEqual(spawn.call_args.kwargs[stream], exe.subprocess.DEVNULL)
            for args in ({'command': 'anything'}, {'env': {}}):
                with self.assertRaises(vault.SecretError):
                    exe.execute(self.root, self.run_id, exe.GITHUB_CHECK, args)
            with patch.object(exe.subprocess, 'run', side_effect=OSError('child-canary')):
                with self.assertRaises(vault.SecretError) as error:
                    exe.execute(self.root, self.run_id, exe.GITHUB_CHECK, {})
                self.assertNotIn('canary', str(error.exception))
                self.assertIsNone(error.exception.__context__)

    def test_terminal_commit_erases_before_publication(self):
        from test_run_store import RunStoreTests
        from evolis.run_store import RunStore
        fixture = RunStoreTests(); fixture.setUp(); self.addCleanup(fixture.doCleanups)
        self.root = fixture.profile
        run_id = fixture.create()
        self.save('terminal-canary', run=run_id)
        RunStore(self.root).commit(run_id, expected_revision=0, task_states={'A': 'F'}, decision={'kind': 'test'})
        with self.assertRaises(vault.SecretError):
            vault.select_secret(self.root, run_id, 'GH_TOKEN')

    def test_policy_and_no_downgrade(self):
        for name in ['LD_API_KEY','PYTHON_TOKEN','EVOLIS_MASTER_KEY','GIT_TOKEN','PATH','HOME','a_TOKEN','APP_KEY\n']:
            with self.assertRaises(vault.SecretError):
                vault.validate_env_name(name)
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(vault.SecretError):
                self.save('no-key-canary')
            self.assertFalse((self.root / 'evolis/secrets.enc.json').exists())
            with patch.dict(os.environ, EVOLIS_SECRET_ALLOW_KEYFILE='1'):
                self.save('file-canary')
                self.assertEqual((self.root / 'evolis/secrets.key').stat().st_mode & 0o777, 0o600)
            with self.assertRaises(vault.SecretError):
                self.save('no-fallback')

    def test_tampered_index_and_swapped_profile_rejected(self):
        import shutil
        self.save('copy-canary')
        copy = self.root / 'other-profile'
        shutil.copytree(self.root / 'evolis', copy / 'evolis')
        with self.assertRaises(vault.SecretError):
            vault.select_secret(copy, self.run_id, 'GH_TOKEN')
        path = self.root / 'evolis/secrets.enc.json'
        row = json.loads(path.read_text()); row['index'] = 'tampered'
        path.write_text(json.dumps(row))
        with self.assertRaises(vault.SecretError):
            self.save('never-overwrite')

    def test_interrupted_publication_fails_closed(self):
        self.save('old-canary')
        (self.root / 'evolis/secrets.enc.pending').touch()
        with self.assertRaises(vault.SecretError):
            vault.select_secret(self.root, self.run_id, 'GH_TOKEN')
        with self.assertRaises(vault.SecretError):
            self.save('new-canary')

    def test_native_key_preferred_pinned_and_transaction_reversible(self):
        from unittest.mock import Mock
        backend = Mock()
        keys = {}
        backend.get_password.side_effect = lambda service, account: keys.get((service, account))
        backend.set_password.side_effect = lambda service, account, key: keys.update({(service, account):key})
        with patch.object(vault, '_native_backend', return_value=backend):
            self.save('original')
            with self.assertRaises(vault.SecretError):
                with vault.secret_transaction(self.root, self.run_id, [{'name':'GH_TOKEN'}], {'GH_TOKEN':'replacement'}):
                    raise RuntimeError('simulated publication failure')
            self.assertEqual(vault.select_secret(self.root, self.run_id, 'GH_TOKEN'), 'original')
        with self.assertRaises(vault.SecretError):
            self.save('should-not-fall-back-to-env')
