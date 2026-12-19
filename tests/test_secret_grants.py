import base64
import hashlib
import json
import os
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import Mock, patch

from pydantic import ValidationError

from evolis.contracts.secrets import GrantBinding, GrantRequest, Scope
from evolis.core.secrets import env_secrets as vault
from evolis.core.secrets.grants import ClaimRef, GrantApproval, GrantContext, GrantDenied, GrantStore, UseResult
from evolis.storage.database import Database

_RUN = 'a' * 32
_TOOL = 'synthetic_consumer'
_NAME = 'TEST_TOKEN'
_OTHER_NAME = 'OTHER_TOKEN'
_KEY_FP = '0123456789abcdef'


class GrantTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = Database.for_profile(self.root)
        self.now = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self.store = self.new_store()

    def new_store(self):
        return GrantStore(self.root, clock=lambda: self.now)

    def context(self, *, run=_RUN, task='Review', claim='claim-1', tool=_TOOL, scope: Scope = 'project'):
        return GrantContext(
            profile_root=self.root, project='demo', claim=ClaimRef(run_id=run, task=task, claim_id=claim),
            binding=GrantBinding(run_id=run, task=task, tool=tool, secret=_NAME, scope=scope,
                                 project='demo' if scope == 'project' else None),
            requires_secrets=frozenset({_NAME}), allowed_tools=frozenset({tool}),
        )

    def approved(self, ctx, *, approval_id='approval-1', limit=2):
        request = GrantRequest(**ctx.binding.model_dump(), max_uses=limit, expires_at=self.now + timedelta(seconds=10))
        approval = GrantApproval(approval_id=approval_id, claim=ctx.claim, profile_root=ctx.profile_root,
                                 project=ctx.project, request=request)
        return request, approval

    def issue(self, ctx, **opts):
        request, approval = self.approved(ctx, **opts)
        return self.store.issue(request, ctx, approval=approval)

    def events(self):
        with self.db.connect() as conn:
            return [(kind, json.loads(details)) for kind, details in conn.execute(
                'SELECT event_type, details_json FROM audit_events ORDER BY event_id',
            )]

    def denied(self, code, fn, *args, **kwargs):
        with self.assertRaises(GrantDenied) as exc:
            fn(*args, **kwargs)
        self.assertEqual(exc.exception.error.model_dump(), {'code': code})
        self.assertEqual(str(exc.exception), code)

    def test_exact_verified_approval_is_required_and_cannot_be_replayed(self):
        ctx = self.context()
        request, approval = self.approved(ctx)
        self.denied('approval_required', self.store.issue, request, ctx)
        self.denied('approval_required', self.store.issue, request.model_copy(update={'max_uses': 3}), ctx,
                    approval=approval)
        self.denied('approval_required', self.store.issue, request, self.context(claim='claim-2'), approval=approval)
        self.denied('approval_required', self.store.issue, request, ctx,
                    approval=approval.model_copy(update={'profile_root': self.root / 'other'}))
        self.assertEqual(self.events(), [])
        grant = self.store.issue(request, ctx, approval=approval)
        self.assertEqual(grant.request, request)
        self.denied('approval_required', self.new_store().issue, request, ctx, approval=approval)
        self.assertEqual([kind for kind, _ in self.events()], ['grant.issued'])

    def test_grant_not_a_bearer_credential(self):
        ctx = self.context(scope='profile')
        grant = self.issue(ctx)
        other_name = ctx.model_copy(update={'binding': ctx.binding.model_copy(update={'secret': _OTHER_NAME}),
                                            'requires_secrets': frozenset({_OTHER_NAME})})
        bad_contexts = [self.context(scope='profile', claim='claim-2'), self.context(scope='profile', task='Other'),
                        self.context(scope='profile', tool='other'), other_name,
                        ctx.model_copy(update={'project': 'other'}), self.context(),
                        ctx.model_copy(update={'profile_root': self.root / 'other'})]
        for invalid in bad_contexts:
            with self.subTest(invalid=invalid):
                self.denied('scope_mismatch', self.store.consume, grant.grant_id, invalid)
        self.denied('grant_not_found', self.store.consume, grant.grant_id, self.context(run='b' * 32))
        other_root = self.root / 'other'
        other_root.mkdir()
        other_store = GrantStore(other_root, clock=lambda: self.now)
        self.denied('grant_not_found', other_store.consume, grant.grant_id,
                    ctx.model_copy(update={'profile_root': other_root}))
        self.assertEqual(self.store.consume(grant.grant_id, ctx).use_number, 1)

    def test_static_policy_is_checked_at_issuance_and_every_use(self):
        ctx = self.context(scope='run')
        request, approval = self.approved(ctx)
        grant = self.store.issue(request, ctx, approval=approval)
        for field, code in [('requires_secrets', 'not_declared'), ('allowed_tools', 'tool_not_allowed')]:
            invalid = ctx.model_copy(update={field: frozenset()})
            self.denied(code, self.store.issue, request, invalid, approval=approval)
            self.denied(code, self.store.consume, grant.grant_id, invalid)
        self.assertEqual(self.store.consume(grant.grant_id, ctx).use_number, 1)

    def test_expiry_inclusive_and_no_budget_charged(self):
        ctx = self.context()
        request, approval = self.approved(ctx, limit=1)
        grant = self.store.issue(request, ctx, approval=approval)
        self.now = request.expires_at
        self.denied('expired', self.store.consume, grant.grant_id, ctx)
        self.denied('expired', self.store.issue, request, ctx, approval=approval)
        self.assertEqual(len(self.events()), 1)

    def test_individual_claim_and_run_revocation_persist(self):
        ctx = self.context()
        grant = self.issue(ctx)
        self.assertTrue(self.store.revoke(_RUN, grant.grant_id))
        self.assertFalse(self.store.revoke(_RUN, grant.grant_id))
        self.denied('revoked', self.new_store().consume, grant.grant_id, ctx)
        replacement = self.issue(ctx, approval_id='approval-2')
        self.assertTrue(self.store.revoke_claim(ctx.claim))
        self.assertFalse(self.store.revoke_claim(ctx.claim))
        self.denied('revoked', self.new_store().consume, replacement.grant_id, ctx)
        request, approval = self.approved(ctx, approval_id='approval-3')
        self.denied('revoked', self.store.issue, request, ctx, approval=approval)
        fresh = self.context(claim='claim-2')
        fresh_grant = self.issue(fresh, approval_id='approval-4')
        self.assertEqual(self.store.consume(fresh_grant.grant_id, fresh).use_number, 1)
        self.assertTrue(self.store.revoke_run(_RUN))
        self.assertFalse(self.store.revoke_run(_RUN))
        self.denied('revoked', self.new_store().consume, fresh_grant.grant_id, fresh)
        third = self.context(claim='claim-3')
        request, approval = self.approved(third, approval_id='approval-5')
        self.denied('revoked', self.store.issue, request, third, approval=approval)

    def test_revocation_fences_even_with_no_existing_grants(self):
        ctx = self.context()
        request, approval = self.approved(ctx)
        self.assertTrue(self.store.revoke_claim(ctx.claim))
        self.denied('revoked', self.store.issue, request, ctx, approval=approval)
        other = self.context(run='b' * 32)
        self.assertTrue(self.store.revoke_run(other.claim.run_id))
        request, approval = self.approved(other)
        self.denied('revoked', self.store.issue, request, other, approval=approval)

    def test_concurrent_consumptions_never_exceed_budget(self):
        ctx = self.context()
        grant = self.issue(ctx, limit=3)
        clients = 8
        barrier = Barrier(clients)

        def spend():
            store = self.new_store()
            barrier.wait(timeout=10)
            try:
                return store.consume(grant.grant_id, ctx).use_number
            except GrantDenied as exc:
                self.assertEqual(exc.error.code, 'uses_exhausted')
                return None

        with ThreadPoolExecutor(max_workers=clients) as pool:
            futures = [pool.submit(spend) for _ in range(clients)]
            spent = [future.result(timeout=20) for future in futures]
        self.assertEqual(sorted(n for n in spent if n is not None), [1, 2, 3])
        self.assertEqual([data['use_number'] for kind, data in self.events() if kind == 'secret_used'], [1, 2, 3])
        self.denied('uses_exhausted', self.new_store().consume, grant.grant_id, ctx)

    def test_issue_and_revoke_race_never_leaves_a_usable_grant(self):
        ctx = self.context()
        request, approval = self.approved(ctx)
        barrier = Barrier(2)

        def issue():
            barrier.wait(timeout=10)
            try:
                return self.new_store().issue(request, ctx, approval=approval)
            except GrantDenied as exc:
                self.assertEqual(exc.error.code, 'revoked')
                return None

        def revoke():
            barrier.wait(timeout=10)
            return self.new_store().revoke_claim(ctx.claim)

        with ThreadPoolExecutor(max_workers=2) as pool:
            issue_future, revoke_future = pool.submit(issue), pool.submit(revoke)
            grant = issue_future.result(timeout=20)
            self.assertTrue(revoke_future.result(timeout=20))
        if grant is not None:
            self.denied('revoked', self.store.consume, grant.grant_id, ctx)
        self.denied('revoked', self.store.issue, request, ctx, approval=approval)

    def test_audit_failure_rolls_back_consumption(self):
        ctx = self.context()
        grant = self.issue(ctx, limit=1)
        with self.db.connect() as conn:
            conn.execute("""CREATE TRIGGER reject_use BEFORE INSERT ON audit_events WHEN NEW.event_type = 'secret_used'
                            BEGIN SELECT RAISE(ABORT, 'injected audit failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.consume(grant.grant_id, ctx)
        with self.db.connect() as conn:
            conn.execute('DROP TRIGGER reject_use')
        self.assertEqual(self.store.consume(grant.grant_id, ctx).use_number, 1)

    def test_a5_result_is_typed_metadata_only_and_append_only(self):
        ctx = self.context()
        grant = self.issue(ctx, limit=1)
        use = self.store.consume(grant.grant_id, ctx)
        result = UseResult(outcome='succeeded', key_fingerprint=_KEY_FP)
        self.denied('grant_not_found', self.store.record_result, use.model_copy(update={'use_number': 2}), result)
        self.denied('grant_not_found', self.store.record_result, use.model_copy(update={'tool': 'other'}), result)
        with self.assertRaises(ValidationError):
            UseResult.model_validate({'outcome': 'failed', 'output': 'synthetic-material'})
        with self.assertRaises(ValidationError):
            UseResult(outcome='failed', key_fingerprint='synthetic-material')
        with self.assertRaises(ValidationError):
            UseResult(outcome='succeeded')
        self.assertNotIn('key_fingerprint', use.model_dump())
        self.assertTrue(self.store.record_result(use, result))
        self.assertFalse(self.new_store().record_result(use, result))
        with self.assertRaisesRegex(ValueError, 'already recorded'):
            self.store.record_result(use, UseResult(outcome='failed'))
        self.assertEqual(self.events()[-2:], [
            ('secret_used', use.model_dump(mode='json')),
            ('grant.use_result', {'grant_id': grant.grant_id, 'use_number': 1, 'result': result.model_dump()}),
        ])
        with self.db.connect() as conn, self.assertRaises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM audit_events WHERE event_type = 'grant.use_result'")
        self.denied('uses_exhausted', self.store.consume, grant.grant_id, ctx)

    def test_failed_resolution_still_spends_and_can_be_audited_after_revocation(self):
        ctx = self.context()
        grant = self.issue(ctx, limit=1)
        use = self.store.consume(grant.grant_id, ctx)
        self.assertTrue(self.store.revoke_claim(ctx.claim))
        self.assertTrue(self.new_store().record_result(use, UseResult(outcome='secret_unavailable')))
        self.assertEqual(self.events()[-1][1]['result'], {'outcome': 'secret_unavailable', 'key_fingerprint': None})
        self.denied('revoked', self.store.consume, grant.grant_id, ctx)

    def isolated_vault(self):
        key = os.urandom(32)
        env = {'EVOLIS_SECRET_MASTER_KEY': base64.urlsafe_b64encode(key).decode(), _NAME: 'ambient'}
        for guard in (patch.dict(os.environ, env, clear=True), patch.object(vault, '_native_backend', return_value=None)):
            guard.start()
            self.addCleanup(guard.stop)
        return hashlib.sha256(key).hexdigest()[:16]

    def test_inject_exact_slot_after_spend_and_clear_child_environment(self):
        fingerprint = self.isolated_vault()
        slots = [('profile', None), ('project', 'demo'), ('run', _RUN)]
        for scope, subject in slots:
            vault.set_scoped_secret(self.root, scope=scope, subject=subject, name=_NAME, value='canary-' + scope)
        for scope, _ in slots:
            ctx = self.context(scope=scope)
            grant = self.issue(ctx, approval_id=scope, limit=1)
            seen = []

            def child(env):
                seen.append((env.copy(), env, self.events()[-1][0]))
                return True

            outcome = self.store.inject(grant.grant_id, ctx, child)
            self.assertEqual(seen, [({_NAME: 'canary-' + scope}, {}, 'secret_used')])
            self.assertEqual(os.environ[_NAME], 'ambient')
            self.assertEqual(outcome, UseResult(outcome='succeeded', key_fingerprint=fingerprint))
            self.assertEqual(self.events()[-1][1]['result'], outcome.model_dump())
            self.denied('uses_exhausted', self.new_store().inject, grant.grant_id, ctx, child)
            self.assertEqual(len(seen), 1)
        self.assertNotIn('canary-', json.dumps(self.events()))

    def test_injection_denial_precedes_vault_and_missing_slot_never_falls_back(self):
        self.isolated_vault()
        vault.set_scoped_secret(self.root, scope='profile', name=_NAME, value='profile-canary')
        ctx = self.context()
        grant = self.issue(ctx, limit=1)
        child = Mock()
        with patch.object(vault, 'deliver_scoped_secret') as resolve:
            self.denied('scope_mismatch', self.store.inject, grant.grant_id, self.context(claim='other'), child)
            resolve.assert_not_called()
        result = self.store.inject(grant.grant_id, ctx, child)
        self.assertEqual(result, UseResult(outcome='secret_unavailable'))
        self.denied('uses_exhausted', self.store.inject, grant.grant_id, ctx, child)
        self.assertEqual([kind for kind, _ in self.events()], ['grant.issued', 'secret_used', 'grant.use_result'])
        child.assert_not_called()

    def test_child_errors_and_output_stay_private_and_revocation_fences_injection(self):
        self.isolated_vault()
        ctx = self.context(scope='run')
        vault.set_scoped_secret(self.root, scope='run', subject=_RUN, name=_NAME, value='private-canary')
        grant = self.issue(ctx, limit=3)
        child = Mock(side_effect=[RuntimeError('private-canary'), 'private-canary'])
        for _ in range(2):
            result = self.store.inject(grant.grant_id, ctx, child)
            self.assertEqual(result.outcome, 'failed')
            self.assertEqual(child.call_args.args, ({},))
        self.store.revoke_claim(ctx.claim)
        self.denied('revoked', self.new_store().inject, grant.grant_id, ctx, child)
        self.assertEqual(child.call_count, 2)
        self.assertNotIn('private-canary', json.dumps(self.events()))
