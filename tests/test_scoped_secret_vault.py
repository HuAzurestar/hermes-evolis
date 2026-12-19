import base64
import json
import os
import shutil
import unittest
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from evolis.core.secrets import env_secrets as vault

_RUN = 'a' * 32
_NAME = 'DEMO_TOKEN'
_CANARY = 'synthetic-canary'


class ScopedSecretVaultTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(temp.cleanup)
        self.profile = Path(temp.name)
        self.path = self.profile / 'evolis/secrets.enc.json'
        self.key = base64.urlsafe_b64encode(os.urandom(32)).decode()
        env = patch.dict(os.environ, {'EVOLIS_SECRET_MASTER_KEY': self.key}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        native = patch.object(vault, '_native_backend', return_value=None)
        self.native = native.start()
        self.addCleanup(native.stop)

    def store(self, scope, subject=None, value=_CANARY, name=_NAME):
        return vault.set_scoped_secret(self.profile, scope=scope, subject=subject, name=name, value=value)

    def read(self, scope, subject=None, name=_NAME):
        return vault.read_scoped_secret(self.profile, scope=scope, subject=subject, name=name)

    def revoke(self, scope, subject=None):
        return vault.revoke_scoped_secret(self.profile, scope=scope, subject=subject, name=_NAME)

    def list(self, scope, subject=None):
        return vault.list_scoped_secrets(self.profile, scope=scope, subject=subject)

    def test_public_exports_include_legacy_selector_and_scoped_vault(self):
        self.assertEqual(set(vault.__all__), {
            'KeySource', 'Scope', 'ScopedSecretMetadata', 'SecretError', 'cleanup_run_secrets',
            'deliver_scoped_secret', 'list_scoped_secrets', 'read_scoped_secret', 'rekey_scoped_vault',
            'revoke_scoped_secret',
            'secret_transaction', 'select_secret', 'set_scoped_secret', 'store_secrets', 'validate_env_name',
            'vault_health',
        })
        self.assertTrue(all(hasattr(vault, name) for name in vault.__all__))

    def test_exact_scope_and_noncolliding_subjects(self):
        self.store('profile', value='profile-canary')
        self.store('project', 'profile', value='project-profile-canary')
        self.store('project', _RUN, value='project-run-canary')
        self.store('run', _RUN, value='run-canary')
        self.store('run', _RUN, value='new-run-canary')
        self.assertEqual(self.read('profile'), 'profile-canary')
        self.assertEqual(self.read('project', 'profile'), 'project-profile-canary')
        self.assertEqual(self.read('project', _RUN), 'project-run-canary')
        self.assertEqual(self.read('run', _RUN), 'new-run-canary')
        for scope, subject in [('project', 'missing'), ('run', 'b' * 32)]:
            with self.subTest(scope=scope), self.assertRaises(vault.SecretError):
                self.read(scope, subject)
        self.assertEqual(vault.select_secret(self.profile, 'b' * 32, _NAME), 'profile-canary')
        vault.cleanup_run_secrets(self.profile, _RUN)
        self.assertEqual(self.read('project', _RUN), 'project-run-canary')
        with self.assertRaises(vault.SecretError):
            self.read('run', _RUN)

    def test_metadata_only_and_exact_revoke(self):
        self.store('profile')
        receipt = self.store('project', 'demo')
        self.store('project', 'demo', name='APP_KEY')
        with patch.object(vault, '_open', wraps=vault._open) as open_record:
            listed = self.list('project', 'demo')
            open_record.assert_called_once()  # Only the authenticated index is opened.
        self.assertEqual(asdict(receipt), {'scope': 'project', 'subject': 'demo', 'name': _NAME})
        self.assertEqual(listed, (vault.ScopedSecretMetadata('project', 'demo', 'APP_KEY'), receipt))
        text = self.path.read_text()
        self.assertEqual(set(json.loads(text)), {'source', 'index'})
        self.assertNotIn(_CANARY, text)
        self.assertNotIn(_NAME, text)
        if os.name != 'nt':
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(self.revoke('project', 'demo'))
        snapshot = self.path.read_bytes()
        self.assertFalse(self.revoke('project', 'demo'))
        self.assertEqual(self.path.read_bytes(), snapshot)
        self.assertEqual(self.list('project', 'demo'), listed[:1])
        self.assertEqual(self.read('profile'), _CANARY)
        with self.assertRaises(vault.SecretError):
            self.read('project', 'demo')

    def test_invalid_inputs_and_missing_vault_do_not_provision_keys(self):
        for scope, subject in [('unknown', None), ('profile', 'demo'), ('project', None),
                               ('project', '../demo'), ('project', 'demo\n'), ('run', None), ('run', 'bad')]:
            with self.subTest(scope=scope, subject=subject), self.assertRaises(vault.SecretError):
                self.store(scope, subject)
        for value in ('', '\x00', '\ud800', 'x' * 65537):
            with self.assertRaises(vault.SecretError):
                self.store('profile', value=value)
        with self.assertRaises(vault.SecretError):
            self.store('profile', name='EVOLIS_FAKE_TOKEN')
        self.assertEqual(self.list('profile'), ())
        self.assertFalse(self.revoke('profile'))
        with self.assertRaises(vault.SecretError):
            self.read('profile')
        with self.assertRaises(vault.SecretError):
            vault.rekey_scoped_vault(self.profile, target_source='keychain')
        self.native.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_rekey_reseals_all_scopes_and_pins_explicit_source(self):
        vault.store_secrets(self.profile, _RUN, [{'name': _NAME, 'scope': 'profile'}], {_NAME: 'legacy-canary'})
        self.store('run', _RUN)
        self.store('project', 'demo')
        rows_before = self.index()
        backend = Mock()
        backend.get_password.return_value = None
        self.native.return_value = backend
        vault.rekey_scoped_vault(self.profile, target_source='keychain')
        backend.set_password.assert_called_once()
        backend.get_password.return_value = backend.set_password.call_args.args[2]
        rows_after = self.index()
        self.assertEqual(set(rows_after), set(rows_before))
        for owner, records in rows_before.items():
            self.assertEqual(set(rows_after[owner]), set(records))
            self.assertNotEqual(rows_after[owner], records)
        self.assertEqual(json.loads(self.path.read_text())['source'], 'keychain')
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(self.read('project', 'demo'), _CANARY)
            self.assertEqual(vault.select_secret(self.profile, _RUN, _NAME), _CANARY)
            self.assertEqual(vault.select_secret(self.profile, 'b' * 32, _NAME), 'legacy-canary')
        self.native.return_value = None
        with self.assertRaises(vault.SecretError):
            self.read('project', 'demo')
        self.native.return_value = backend
        vault.rekey_scoped_vault(self.profile, target_source='env')
        self.native.return_value = None
        self.assertEqual(self.read('project', 'demo'), _CANARY)
        self.assertEqual(self.read('profile'), 'legacy-canary')

    def index(self):
        return vault._load(self.profile, self.path)[4]

    @unittest.skipIf(os.name == 'nt', 'POSIX-only private keyfile')
    def test_keyfile_switch_requires_opt_in_for_write_and_read(self):
        self.store('profile')
        before = self.path.read_bytes()
        with self.assertRaises(vault.SecretError):
            vault.rekey_scoped_vault(self.profile, target_source='file')
        self.assertEqual(self.path.read_bytes(), before)
        with patch.dict(os.environ, EVOLIS_SECRET_ALLOW_KEYFILE='1'):
            vault.rekey_scoped_vault(self.profile, target_source='file')
            self.assertEqual(self.read('profile'), _CANARY)
        self.assertEqual((self.path.parent / 'secrets.key').stat().st_mode & 0o777, 0o600)
        with self.assertRaises(vault.SecretError):
            self.read('profile')

    def test_failed_rekey_leaves_old_envelope_unchanged_and_redacts_error(self):
        self.store('profile')
        before = self.path.read_bytes()
        backend = Mock()
        backend.get_password.return_value = base64.urlsafe_b64encode(os.urandom(32)).decode()
        self.native.return_value = backend
        with (patch.object(os, 'replace', side_effect=OSError(_CANARY)),
              self.assertRaises(vault.SecretError) as caught):
            vault.rekey_scoped_vault(self.profile, target_source='keychain')
        self.assertNotIn(_CANARY, str(caught.exception))
        self.assertIsNone(caught.exception.__context__)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.read('profile'), _CANARY)
        with self.assertRaises(vault.SecretError):
            vault.rekey_scoped_vault(self.profile, target_source='env')
        self.assertEqual(self.path.read_bytes(), before)

    def test_project_ciphertext_cannot_move_to_another_owner(self):
        self.store('project', 'demo')
        with vault._writer_lock(self.path.with_suffix('.lock')):
            _, source, cipher, _, rows = vault._load(self.profile, self.path)
            rows['project:other'] = rows.pop('project:demo')
            vault._save(self.path, self.profile, source, cipher, rows)
        with self.assertRaises(vault.SecretError):
            self.read('project', 'other')
        backend = Mock()
        backend.get_password.return_value = base64.urlsafe_b64encode(os.urandom(32)).decode()
        self.native.return_value = backend
        before = self.path.read_bytes()
        with self.assertRaises(vault.SecretError):
            vault.rekey_scoped_vault(self.profile, target_source='keychain')
        self.assertEqual(self.path.read_bytes(), before)

    def test_copy_tamper_and_pending_fence_fail_closed(self):
        self.store('project', 'demo')
        other = self.profile / 'other'
        shutil.copytree(self.path.parent, other / 'evolis')
        with self.assertRaises(vault.SecretError):
            vault.list_scoped_secrets(other, scope='project', subject='demo')
        pending = self.path.with_suffix('.pending')
        pending.touch()
        actions = (lambda: self.read('project', 'demo'), lambda: self.list('project', 'demo'),
                   lambda: self.revoke('project', 'demo'), lambda: self.store('project', 'demo'),
                   lambda: vault.rekey_scoped_vault(self.profile, target_source='keychain'))
        for action in actions:
            with self.assertRaises(vault.SecretError):
                action()
        pending.unlink()
        row = json.loads(self.path.read_text())
        row['index'] = 'tampered'
        self.path.write_text(json.dumps(row))
        before = self.path.read_bytes()
        for action in actions:
            with self.assertRaises(vault.SecretError):
                action()
        self.assertEqual(self.path.read_bytes(), before)
