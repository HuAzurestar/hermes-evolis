"""Disposable host ledger: correlate a simulated POST to the original Run decision, not its caller."""

import json

from test_merge_train_flow import git
from test_train_staging_owner import Authority

from evolis.connectors.github.pack_dispatch import staging_branch
from evolis.core.run_store import RunStore
from evolis.train import staging, trigger
from evolis.train.graph import digest

__all__ = ['Sender']

_ROUTES = {
    'pack': ('pack_dispatch', trigger.START),
    'baseline': ('pack_baseline', trigger.BASE_START),
    'subset': ('pack_subset', trigger.SUB_START),
}


class Sender:
    def __init__(self, case, plan, number):
        self.case = case
        self.plan = plan
        self.trigger = plan['trigger_id']
        self.branch = staging_branch(plan)
        self.port, self.tool = _ROUTES[plan['phase']]
        self.number = number
        self.file = case.root / ('simulated-receipt-' + self.trigger + '.json')
        self.auth = Authority(plan, 78, self.request, lambda: case.now)
        self.auth.grant.update(approval_id='fixture-' + self.trigger, valid_from=case.now, expires_at=case.now + 10)
        self.posts = []
        self.revoke_after_intent = False
        self.actor = self.auth.owner['actor_id']

    def install(self, *, send=True):
        row = staging.PhaseHost(self.case.root, self.plan['phase'], self.auth.connect(), send=send)
        staging.install(self.case.host, (row,))
        if getattr(self.case.host, self.port) is not row:
            raise AssertionError('Wrong phase port')
        self.case.read_path = self.read

    def intents(self):
        snapshot = RunStore(self.case.root).read(self.case.key)
        return [d for d in snapshot['decisions'] if d['kind'] == 'delivery_write_intent'
                and d.get('write_key') == 'pack:' + self.trigger]

    def unique(self):
        intent, = self.intents()
        fields = ('task_name', 'claim_id', 'binding_id', 'stop_revision')
        if (self.case.key != self.plan['pack_run_id'] or intent['tool_name'] != self.tool
                or any(intent[k] != self.plan[k] for k in fields)):
            raise AssertionError('Wrong native intent owner')
        scope = intent['pack_scope']
        if (scope['trigger_id'] != self.trigger or scope['branch'] != self.branch
                or scope['staging']['owner_digest'] != digest(self.auth.owner)
                or scope['workflow_id'] != self.auth.owner['workflow_id']
                or scope['after_run_id'] != self.number - 1):
            raise AssertionError('Mismatched native intent')
        return scope

    def request(self, path, *, body=None):
        prefix = 'repos/' + self.plan['repository'] + '/'
        if not path.startswith(prefix):
            raise AssertionError(path)
        key = path.removeprefix(prefix)
        if body is not None:
            self.posts.append(key)
            return self.record(key, body)
        if key == 'actions/workflows/pack.yml':
            if self.revoke_after_intent and self.intents():
                self.auth.grant['revoked'] = True
            return dict(id=78, state='active', path='.github/workflows/pack.yml')
        if key == 'actions/workflows/78/runs?per_page=1':
            return dict(total_count=1, workflow_runs=[dict(id=self.number - 1)])
        return self.read(key)

    def record(self, path, body):
        scope = self.unique()
        if (path != 'actions/workflows/78/dispatches' or scope['grant_digest'] != digest(self.auth.grant)
                or body != dict(ref=self.branch, inputs={'trigger_id': self.trigger}, return_run_details=True)):
            raise AssertionError('Request not covered by committed scope')
        suffix = f"{self.plan['repository']}/actions/runs/{self.number}"
        response = dict(workflow_run_id=self.number, run_url='https://api.github.com/repos/' + suffix,
                        html_url='https://github.com/' + suffix)
        with self.file.open('x', encoding='utf-8') as stream:
            json.dump(dict(action='workflow_dispatch', intent_digest=digest(scope), response=response), stream)
        raise TimeoutError('Simulated loss after recording original provider response')

    def lookup(self, key):
        if key != self.trigger:
            raise AssertionError('Foreign receipt lookup')
        return [json.loads(self.file.read_bytes())] if self.file.exists() else []

    def reconnect(self):
        self.case.host.close()
        self.case.now += 15
        self.case.host = self.case.new_host()
        other = Sender(self.case, self.plan, self.number)
        other.auth.grants.side_effect = AssertionError('Grant requested during read-only recovery')
        other.auth.principal.side_effect = AssertionError('Write principal requested during recovery')
        other.auth.receipts.side_effect = other.lookup
        other.install(send=False)
        return other

    def read(self, key):
        head = self.plan['head_sha']
        base = self.plan['base_sha']
        if key == 'branches/' + self.branch:
            return dict(name=self.branch, protected=True, commit={'sha': head})
        if key in ('git/ref/heads/develop', 'git/ref/heads/' + self.branch):
            sha = base if key == 'git/ref/heads/develop' else head
            return dict(ref=key.replace('git/ref/', 'refs/'), object=dict(type='commit', sha=sha))
        if key == 'git/commits/' + head:
            return dict(sha=head, tree={'sha': git(self.case.repo, 'rev-parse', head + '^{tree}')})
        outcome = 'failure' if self.plan['phase'] == 'pack' else 'success'
        if key == f'actions/runs/{self.number}':
            return dict(self.case.run_data, id=self.number, head_sha=head, head_branch=self.branch,
                        actor={'id': self.actor}, repository=self.auth.repo, conclusion=outcome,
                        display_title='Evolis Pack: ' + self.trigger, created_at='1970-01-01T00:05:00Z')
        if key == f'actions/runs/{self.number}/attempts/1/jobs?per_page=100':
            job = dict(self.case.job, id=self.number + 20, run_id=self.number, head_sha=head, conclusion=outcome)
            return dict(total_count=1, jobs=[job])
        raise AssertionError(key)
