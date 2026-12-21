"""A real temporary Pack claim and native restart; simulated host authority and GitHub."""

from unittest import TestCase

import test_train_actions_await as fixture
from test_train_staging_owner import Authority

from evolis.core.await_engine import AwaitStore
from evolis.train import trigger
from evolis.train.graph import digest

__all__: list[str] = []


class RecoveryTests(TestCase):
    def test_one_intent_reconnect_without_grant_or_second_write(self):
        case = fixture.PackAwaitTests('test_unauthorized_injection_and_lost_response')
        self.addCleanup(case.doCleanups)
        case.setUp()
        repo = case.original['repository']
        root = f'repos/{repo}/'
        posts = []
        scope: dict = {}

        def request(path, *, body=None):
            key = path.removeprefix(root)
            if body is not None:
                posts.append(key)
                row = case.read_run()['decisions'][-1]
                if (row['kind'] != 'delivery_write_intent' or row['write_key'] != 'pack:' + case.trigger
                        or key != 'actions/workflows/78/dispatches' or body['inputs'] != {'trigger_id': case.trigger}):
                    self.fail('POST without original intent')
                scope.update(row['pack_scope'])
                raise TimeoutError('simulated disconnect after dispatch')
            if key == 'actions/workflows/pack.yml':
                return dict(id=78, state='active', path='.github/workflows/pack.yml')
            if key == 'actions/workflows/78/runs?per_page=1':
                return dict(total_count=1, workflow_runs=[dict(id=804)])
            return case.read_path(key)

        auth = Authority(case.original, 78, request, lambda: case.now)
        case.run_data.update(actor={'id': 47}, repository=dict(full_name=repo, id=23))
        case.host.pack_dispatch = auth.connect()
        if 'error' not in case.start_pack(staging=auth.owner) or posts:
            self.fail('Tool caller supplied authority')
        if (case.start_pack().get('error') != 'pack_dispatch_reconcile_required'
                or scope.get('grant_digest') != digest(auth.grant)
                or scope['staging']['owner_digest'] != digest(auth.owner)
                or auth.grant['approval_id'] in str(scope)):
            self.fail('Missing or over-broad host scope')
        self.reconnect(case, auth, posts, scope)

    def reconnect(self, case, auth, posts, scope):
        case.host.close()
        case.now += 20
        case.host = case.new_host()
        case.host.pack_dispatch = auth.connect()
        auth.grants.side_effect = AssertionError('Recovery tried to obtain a new grant')
        auth.principal.side_effect = AssertionError('Recovery tried to obtain a write principal')
        if 'error' not in case.start_pack() or case.read_run()['task_states'][trigger.TASK] != 'R':
            self.fail('Uncorroborated timeout entered Q')
        auth.attest(scope, case.response)
        reply = case.start_pack()
        if reply.get('task_state') != 'Q' or reply['pin'] != dict(scope, actions_run_id=805, actions_attempt=1):
            self.fail(reply)
        rows = case.read_run()['decisions']
        if rows[-1]['kind'] != 'external_operation_started' or rows[-1]['started_at'] != scope['started_at']:
            self.fail('Q was not anchored to the original intent')
        case.host.sweep()
        journal = AwaitStore.for_profile(case.root).read(reply['operation_id'])
        if (journal.started_at != scope['started_at'] or len(posts) != 1
                or sum(r['kind'] == 'delivery_write_intent' for r in rows) != 1):
            self.fail('Recovery reset the clock or repeated a write')
        case.consume()
        proof = case.gate()['gate']
        if (proof['status'] != 'passed' or proof['pin'] != reply['pin'] or proof['dispatchable']
                or proof['job_ids'] != {'integration': 812} or len(posts) != 1):
            self.fail('Gate did not preserve the independently confirmed scope')
