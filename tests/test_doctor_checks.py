"""Operator-facing doctor checks against real disposable Profile data."""

import base64
import contextlib
import io
import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch

from evolis.adapters.hermes.lifecycle import Installation, lifecycle
from evolis.contracts.secrets import GrantBinding, GrantRequest
from evolis.core.run_store import RunStore
from evolis.core.secrets import env_secrets
from evolis.core.secrets.grants import ClaimRef, GrantApproval, GrantContext, GrantStore
from evolis.core.workflow import CapabilityRegistry
from evolis.storage.database import Database
from evolis.surfaces.cli.cli import main


class DoctorTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        target = Installation(Path(temp.name), Path(sys.executable))
        target.home.mkdir(parents=True)
        target.mark_profile()
        target.config.write_text('{}\n', encoding='utf-8')
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(lifecycle('install', target), 0)
        self.target = target
        self.profile = target.home
        self.env_file = self.profile / '.env'
        env = patch.dict(os.environ, {'HERMES_PYTHON': sys.executable}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def doctor(self):
        output = io.StringIO()
        with (patch('evolis.lifecycle.resolve_root', return_value=self.target.root),
              contextlib.redirect_stdout(output), contextlib.redirect_stderr(output)):
            self.assertEqual(main(['doctor', '--profile', self.target.name]), 0)
        return output.getvalue()

    def test_doctor_distinguishes_legacy_and_old_plugin_without_changing_lease(self):
        path = self.profile / 'evolis/wake.lease'
        path.parent.mkdir(exist_ok=True)
        state = dict(pid=42, heartbeat=monotonic(), owner='private-canary')
        path.write_text(json.dumps(state), encoding='ascii')
        legacy = self.doctor()
        if 'plugin_version_unverified' not in legacy or 'plugin_version_mismatch' in legacy:
            self.fail('Legacy lease was not distinguished from a confirmed mismatch')
        state.update(running_plugin_version='0.0.1')
        path.write_text(json.dumps(state), encoding='ascii')
        before = path.read_bytes()
        result = self.doctor()
        if path.read_bytes() != before or 'private-canary' in result:
            self.fail('Doctor modified the lease or exposed the owner identifier')
        for field in ('plugin_version_mismatch', 'pid=42', 'running=0.0.1', 'installed=', 'restart the host Gateway'):
            if field not in result:
                self.fail(f'Missing diagnostic: {field}')

    def test_reports_only_known_deprecated_settings_and_plaintext_credential_presence(self):
        self.env_file.write_text(
            '# GH_TOKEN=comment\nGITHUB_TOKEN=${EXTERNAL_TOKEN}\nMULTICA_TOKEN=\n', encoding='utf-8',
        )
        self.assertNotIn('Plaintext Evolis credential settings', self.doctor())
        text = ('export MULTICA_TOKEN="synthetic-canary"\nMULTICA_TOKEN=\n'
                'EVOLIS_DASHBOARD_LISTEN_PORT=private-setting-value\n'
                'EVOLIS_GITHUB_TOKEN_SENSITIVE_NAME=other-canary\nGH_TOKEN="malformed-canary\n')
        self.env_file.write_text(text, encoding='utf-8')
        with patch.dict(os.environ, {'EVOLIS_ALLOW_LOCAL_CLI_WAKE': 'wake-canary'}):
            result = self.doctor()
        for expected in ('Plaintext Evolis credential settings', 'EVOLIS_DASHBOARD_LISTEN_PORT',
                         'EVOLIS_ALLOW_LOCAL_CLI_WAKE is deprecated', 'invalid assignments'):
            self.assertIn(expected, result)
        for forbidden in ('canary', 'private-setting-value', 'SENSITIVE_NAME'):
            self.assertNotIn(forbidden, result)
        self.assertEqual(self.env_file.read_text(encoding='utf-8'), text)
        self.assertFalse((self.profile / 'evolis.yaml').exists())

    def test_vault_check_does_not_provision_and_authenticates_only_the_index(self):
        state = self.profile / 'evolis'
        before = set(state.iterdir())
        with patch.object(env_secrets, '_native_backend') as backend:
            self.assertIn('no encrypted vault configured', self.doctor())
            backend.assert_not_called()
        self.assertEqual(set(state.iterdir()), before)
        key = base64.urlsafe_b64encode(os.urandom(32)).decode()
        with (patch.dict(os.environ, {'EVOLIS_SECRET_MASTER_KEY': key}),
              patch.object(env_secrets, '_native_backend', return_value=None)):
            env_secrets.set_scoped_secret(self.profile, scope='profile', name='TEST_TOKEN', value='vault-canary')
            vault = state / 'secrets.enc.json'
            initial = vault.read_bytes()
            with patch.object(env_secrets, '_open', wraps=env_secrets._open) as opened:
                checked = self.doctor()
                opened.assert_called_once()
            self.assertIn('encrypted index authenticated', checked)
            self.assertNotIn('vault-canary', checked)
            self.assertNotIn(key, checked)
            self.assertEqual(vault.read_bytes(), initial)
        self.assertIn('Secret vault could not be verified', self.doctor())
        self.assertEqual(vault.read_bytes(), initial)

    def _run(self):
        (self.profile / 'workflow' / 'check.yaml').write_text(
            'schema: evolis.workflow/v1\nid: check\ntasks: [{id: Check, uses: check, rely: []}]\n', encoding='utf-8',
        )
        tasks = self.profile / 'task'
        tasks.mkdir(exist_ok=True)
        (tasks / 'check.yaml').write_text('title: Test\nguide: Verify\ntools: []\nacceptance: []\n', encoding='utf-8')
        store = RunStore(self.profile)
        control = {'claims': {'Check': {'claim_id': 'current'}}}
        run_id = store.create('check', CapabilityRegistry({}, {}), control=control)['run_id']
        store.commit(run_id, expected_revision=0, task_states={'Check': 'R'}, decision={'action': 'claim'})
        return run_id

    def _issue(self, store, run, claim, *, approval, expires=None):
        binding = GrantBinding(scope='run', run_id=run, task='Check', tool='probe', secret='TEST_TOKEN')
        context = GrantContext(
            profile_root=self.profile, claim=ClaimRef(run_id=run, task='Check', claim_id=claim),
            binding=binding, requires_secrets=frozenset({'TEST_TOKEN'}), allowed_tools=frozenset({'probe'}),
        )
        request = GrantRequest(**binding.model_dump(), max_uses=1,
                               expires_at=expires or datetime.now(timezone.utc) + timedelta(minutes=5))
        grant = store.issue(request, context, approval=GrantApproval(
            approval_id=approval, profile_root=self.profile, claim=context.claim, request=request,
        ))
        return grant, context

    def test_grant_diagnostics_distinguish_stale_current_and_unverifiable_claims(self):
        run = self._run()
        store = GrantStore(self.profile)
        self._issue(store, run, 'current', approval='live')
        stale, _ = self._issue(store, run, 'old', approval='stale')
        spent, context = self._issue(store, run, 'old', approval='spent')
        store.consume(spent.grant_id, context)
        fenced, _ = self._issue(store, run, 'old', approval='fenced')
        store.revoke(run, fenced.grant_id)
        now = datetime.now(timezone.utc)
        prior = GrantStore(self.profile, clock=lambda: now - timedelta(minutes=2))
        self._issue(prior, run, 'old', approval='expired', expires=now - timedelta(minutes=1))
        self._issue(store, 'a' * 32, 'missing', approval='unknown')
        database = Database.for_profile(self.profile)
        with database.connect() as conn:
            before = conn.execute('SELECT * FROM audit_events ORDER BY event_id').fetchall()
            result = self.doctor()
            after = conn.execute('SELECT * FROM audit_events ORDER BY event_id').fetchall()
        self.assertEqual(after, before)
        self.assertIn('1 residual Grant(s)', result)
        self.assertIn('1 outstanding Grant(s) lack a verifiable Run snapshot', result)
        self.assertNotIn(stale.grant_id, result)
        self.assertNotIn('TEST_TOKEN', result)
