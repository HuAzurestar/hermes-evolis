"""Synthetic trusted staging records, independent of the protected-ref response."""

from copy import deepcopy
from unittest import TestCase
from unittest.mock import Mock, patch

import test_train_actions_staging as fixture

from evolis.connectors.git.workspace import EVOLIS_REPO, WorkspaceError
from evolis.connectors.github.pack_dispatch import staging_branch
from evolis.train import actions, staging, trigger
from evolis.train.graph import digest

__all__ = ['Authority']


class Authority:
    def __init__(self, plan, workflow, request, clock):
        self.owner: dict = dict(scope=staging.ownership(plan), immutable=True, bypass_disabled=True,
                                generation=1, repository_id=23, actor_id=47, workflow_id=workflow)
        self.grant: dict = dict(action='workflow_dispatch', owner_digest=digest(self.owner), approved=True,
                                revoked=False, approval_id='only-for-fixture', valid_from=90, expires_at=110)
        self.repo = dict(id=23, full_name=EVOLIS_REPO)
        self.owners = Mock(return_value=[self.owner])
        self.grants = Mock(return_value=[self.grant])
        self.receipts = Mock(return_value=[])
        self.request = request
        self.clock = clock
        self.principal = Mock(return_value=47)

    def get(self, path, **kwargs):
        if path == 'repos/' + EVOLIS_REPO and not kwargs:
            return self.repo
        return self.request(path, **kwargs)

    def connect(self):
        return staging.StagingHost(self.get, self.owners, self.grants, self.receipts, self.clock, self.principal)

    def attest(self, scope, response):
        self.receipts.return_value = [dict(intent_digest=digest(scope), action='workflow_dispatch', response=response)]


class OwnerTests(TestCase):
    def setUp(self):
        fx = fixture.StageTests('test_drift_during_final_authorization_denies_post')
        fx.setUp()
        self.fx = fx
        plan = fx.plan
        del plan['trigger_id']
        plan.update(binding_epoch=1, assembly_digest='1' * 64, selection_digest='2' * 64,
                    policy_sha256='3' * 64, workflow_sha256='4' * 64)
        fx.key = plan['trigger_id'] = digest(plan)
        fx.branch = staging_branch(plan)
        fx.branch_row['name'] = fx.branch
        fx.refs[fx.branch] = plan['head_sha']
        row: dict = fx.run_row
        row.update(head_branch=fx.branch, display_title='Evolis Pack: ' + fx.key,
                   actor={'id': 47}, repository=dict(full_name=EVOLIS_REPO, id=23))
        self.auth = Authority(plan, 7, fx.api, fx.host.clock)
        fx.host.pack_dispatch = self.auth.connect()

    def test_exact_scope_and_generation(self):
        fx, auth = self.fx, self.auth
        for field in auth.owner['scope']:
            with patch.dict(auth.owner['scope'], {field: 'foreign'}), patch.dict(auth.grant, {}):
                auth.grant['owner_digest'] = digest(auth.owner)
                fx.denied()
        for override in ({'generation': 0}, {'actor_id': True}, {'immutable': 1}, {'bypass_disabled': False},
                         {'repository_id': 88}, {'workflow_id': 5}):
            with patch.dict(auth.owner, override), patch.dict(auth.grant, {}):
                auth.grant['owner_digest'] = digest(auth.owner)
                fx.denied()
        for lookup in (auth.owners, auth.grants):
            row = lookup.return_value[0]
            for unknown in ([], None, [row, row]):
                lookup.return_value = unknown
                fx.denied()
            lookup.return_value = [row]
        if fx.posts or fx.snapshot['decisions']:
            self.fail('Unknown ownership reached intent')

    def test_authorization_lifetime_and_purpose(self):
        for change in ({'revoked': True}, {'valid_from': 101}, {'expires_at': 100}, {'expires_at': float('nan')},
                       {'approved': 1}, {'action': 'push'}, {'approval_id': ''}, {'owner_digest': 'foreign'}):
            with patch.dict(self.auth.grant, change):
                self.fx.denied()
        if self.fx.snapshot['decisions'] or self.fx.posts:
            self.fail('Invalid grant reached intent')

    def test_foreign_or_missing_authenticated_sender_never_reserves(self):
        for value in (None, 0, True, '47', 48):
            self.auth.principal.return_value = value
            self.fx.denied()
        if self.fx.posts or self.fx.snapshot['decisions']:
            self.fail('Unverified sender reached intent')

    def test_send_fence_rejects_grant_replacement(self):
        fx = self.fx

        def authorize(**opts):
            fx.authorize(**opts)
            if opts.get('resume_write'):
                self.auth.grant['approval_id'] = 'new-approval'

        try:
            trigger.begin(fx.snapshot, fx.plan, authorize, fx.host)
        except WorkspaceError:
            pass
        else:
            self.fail('Grant rotated during send')
        fx.denied()
        if fx.posts or len(fx.snapshot['decisions']) != 1:
            self.fail('Send or retry after the late rotation')

    def test_read_only_recovery_rejects_ambiguous_or_stale_evidence(self):
        fx, auth = self.fx, self.auth
        first = fx.begin()['pin']
        scope = fx.snapshot['decisions'][0]['pack_scope']
        auth.attest(scope, fx.response)
        auth.grants.side_effect = AssertionError('Should not seek a new grant')
        receipt = auth.receipts.return_value[0]
        for bad in ([], [receipt, receipt], [dict(receipt, intent_digest='wrong')], [dict(receipt, action='push')]):
            auth.receipts.return_value = bad
            fx.denied()
        auth.receipts.return_value = [receipt]
        with patch.dict(auth.owner, generation=2):
            fx.denied()
        with patch.dict(scope, after_run_id=0):
            fx.denied()
        with patch.dict(fx.refs, develop='a' * 40):
            fx.denied()
        with patch.object(fx.host, 'pack_dispatch', fx.port):
            fx.denied()
        for override in ({'actor': {'id': 88}}, {'repository': dict(full_name=EVOLIS_REPO, id=24)}, {'run_attempt': 2}):
            with patch.dict(fx.run_row, override):
                fx.denied()
        if fx.begin()['pin'] != first or len(fx.posts) != 1:
            self.fail('Original provider pin lost or dispatch repeated')
        auth.receipts.assert_called_with(fx.key)
        auth.owners.assert_called_with('refs/heads/' + fx.branch)

    def test_diagnostics_need_distinct_ownership(self):
        for phase, members in [('baseline', []), ('subset', ['a']), ('subset', ['a', 'b'])]:
            plan = deepcopy(self.fx.plan)
            plan.update(phase=phase, ordered_source_run_ids=members, task_name=trigger.TRIAGE,
                        original_trigger_id=plan.pop('trigger_id'), probe_id='d' * 64, claim_id='triage')
            if not members:
                plan['head_sha'] = plan['base_sha']
            plan['trigger_id'] = digest(plan)
            try:
                staging.bind(self.auth.connect(), plan, None)
            except WorkspaceError:
                continue
            self.fail('Reused formal Pack approval for diagnostic')

    def test_ref_owner_replaced_during_provider_read(self):
        fx = self.fx
        fx.begin()
        self.auth.attest(fx.snapshot['decisions'][0]['pack_scope'], fx.response)
        calls = []

        def replace(path, **opts):
            calls.append(path)
            if path.endswith('/git/ref/heads/' + fx.branch):
                self.auth.owner['generation'] += 1
            return fx.api(path, **opts)

        self.auth.request = replace
        fx.denied()
        if not calls or self.auth.owner['generation'] == 1 or len(fx.posts) != 1:
            self.fail('Did not exercise the final ownership fence')

    def test_repository_replacement_between_reservation_and_send(self):
        fx = self.fx

        def swap(**opts):
            fx.authorize(**opts)
            if opts.get('reserve'):
                self.auth.repo['id'] = 88

        try:
            trigger.begin(fx.snapshot, fx.plan, swap, fx.host)
        except WorkspaceError:
            if len(fx.snapshot['decisions']) != 1 or fx.posts:
                self.fail('Expected one fenced intent and no write')
        else:
            self.fail('Same repository name concealed a replacement')

    def test_live_pin_cannot_credit_different_actor(self):
        fx = self.fx
        pin = fx.begin()['pin']
        commit = fx.port.get('git/commits/' + fx.plan['head_sha'])
        if not actions.matches_run(fx.plan, pin, fx.run_row, commit):
            self.fail('Expected exact actor match')
        with patch.dict(fx.run_row, actor={'id': True}):
            if actions.matches_run(fx.plan, pin, fx.run_row, commit):
                self.fail('Credited non-integer actor')
