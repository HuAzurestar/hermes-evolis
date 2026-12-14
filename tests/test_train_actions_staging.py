"""Synthetic GitHub routing; no credentials, writes or real queue."""

from unittest import TestCase
from unittest.mock import Mock

from evolis.connectors.git.workspace import EVOLIS_REPO, WorkspaceError
from evolis.connectors.github.pack_dispatch import PackDispatch
from evolis.train import trigger
from evolis.train.graph import digest

__all__: list[str] = []


class StageTests(TestCase):
    def setUp(self):
        self.plan: dict = dict(repository=EVOLIS_REPO, provider='github_actions', phase='pack',
                               event='workflow_dispatch',
                         provider_workflow='pack-ci.yml', base_sha='b' * 40, head_sha='c' * 40, tree_sha='d' * 40,
                         operation_id='order', assembly_call_id='assembly', pack_run_id='pack', binding_id='owner',
                         task_name=trigger.TASK, claim_id='gate', stop_revision=None, trigger_epoch=1)
        self.key = digest(self.plan)
        self.plan['trigger_id'] = self.key
        self.branch = 'pack-' + self.key
        self.branch_row = dict(name=self.branch, protected=True, commit=dict(sha=self.plan['head_sha']))
        self.refs = {'develop': self.plan['base_sha'], self.branch: self.plan['head_sha']}
        self.posts = []
        self.grant = Mock(return_value=True)
        self.lookup = Mock()
        self.port = PackDispatch(self.api, self.grant, self.lookup)
        self.host = Mock(pack_dispatch=self.port)
        self.host.clock.return_value = 100.0
        self.host.stopped.is_set.return_value = False
        self.root = f'repos/{EVOLIS_REPO}/'
        self.snapshot: dict = dict(control=dict(binding=dict(session_key='test')), decisions=[])
        self.response = dict(workflow_run_id=81, run_url=f'https://api.github.com/{self.root}actions/runs/81',
                             html_url=f'https://github.com/{EVOLIS_REPO}/actions/runs/81')
        self.run_row = dict(id=81, run_attempt=1, workflow_id=7, head_branch=self.branch,
                            head_sha=self.plan['head_sha'],
                        path='.github/workflows/pack-ci.yml', event='workflow_dispatch',
                        repository={'full_name': EVOLIS_REPO}, display_title='Evolis Pack: ' + self.key,
                        created_at='1970-01-01T00:01:40Z')

    def api(self, path, *, body=None):
        if not path.startswith(self.root):
            self.fail(path)
        key = path.removeprefix(self.root)
        if body is not None:
            self.posts.append((key, body))
            return self.response
        if key.startswith('git/ref/heads/'):
            name = key.removeprefix('git/ref/heads/')
            return dict(ref='refs/heads/' + name, object=dict(type='commit', sha=self.refs[name]))
        commit = dict(sha=self.plan['head_sha'], tree={'sha': self.plan['tree_sha']})
        return {'actions/workflows/pack-ci.yml': dict(path='.github/workflows/pack-ci.yml', state='active', id=7),
                'actions/workflows/7/runs?per_page=1': dict(total_count=1, workflow_runs=[dict(id=80)]),
                'branches/' + self.branch: self.branch_row, 'actions/runs/81': self.run_row,
                'git/commits/' + self.plan['head_sha']: commit}[key]

    def authorize(self, **opts):
        if opts.get('reserve'):
            self.snapshot['decisions'].append(dict(kind='delivery_write_intent', task_name=trigger.TASK,
                tool_name=trigger.START, claim_id='gate', binding_id='owner', stop_revision=None,
                write_key=opts['write_key'], pack_scope=opts['push_scope']))

    def begin(self):
        return trigger.begin(self.snapshot, self.plan, self.authorize, self.host)

    def denied(self):
        try:
            self.begin()
        except WorkspaceError:
            return
        self.fail('Unverified staging or recovery admitted')

    def test_unprotected_or_wrong_branch_is_not_a_grant(self):
        original = self.branch_row
        for override in ({'protected': False}, {'protected': 1}, {'name': 'develop'}, {'commit': {'sha': 'a' * 40}}):
            self.branch_row = dict(original, **override)
            self.denied()
        if self.posts or self.snapshot['decisions']:
            self.fail('Failed preflight persisted a dispatch or issued a POST')

    def test_drift_during_final_authorization_denies_post(self):
        def recheck(**opts):
            self.authorize(**opts)
            if not opts:
                self.refs[self.branch] = 'a' * 40
        try:
            trigger.begin(self.snapshot, self.plan, recheck, self.host)
        except WorkspaceError:
            if self.posts:
                self.fail('Dispatched stale branch')
        else:
            self.fail('Branch moved after original preflight')

    def test_revoked_live_fence_after_ref_read_blocks_send(self):
        def revoke(**opts):
            if opts.get('resume_write'):
                raise WorkspaceError('revoked')
            self.authorize(**opts)
        try:
            trigger.begin(self.snapshot, self.plan, revoke, self.host)
        except WorkspaceError:
            if self.posts or len(self.snapshot['decisions']) != 1:
                self.fail('Late revocation was not fenced')
        else:
            self.fail('Expected revocation to stop the write')

    def test_recovery_cannot_adopt_same_sha_different_dispatch(self):
        self.begin()
        self.lookup.return_value = self.response
        original = self.run_row
        for override in ({'run_attempt': 2}, {'display_title': 'Evolis Pack: old'}, {'workflow_id': 9},
                         {'head_branch': 'develop'}, {'created_at': '1970-01-01T00:01:39Z'}):
            self.run_row = dict(original, **override)
            self.denied()
        self.run_row = original
        self.branch_row['protected'] = False
        self.denied()
        self.branch_row['protected'] = True
        self.refs['develop'] = 'a' * 40
        self.denied()
        self.refs['develop'] = self.plan['base_sha']
        result = self.begin()
        if result['pin']['actions_run_id'] != self.response['workflow_run_id'] or len(self.posts) != 1:
            self.fail('Expected one original POST and read-only reconciliation')
