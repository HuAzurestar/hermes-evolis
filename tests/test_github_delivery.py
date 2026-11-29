"""Registered Workflow with real local Git and explicitly simulated provider JSON."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import evolis.github_delivery as g
import evolis.workspace as workspace
from evolis.run_store import RunStore
from evolis.trajectory import TrajectoryStore
from evolis.workspace import _git
import test_guides


class DeliveryTransportTests(unittest.TestCase):
    def test_provider_receives_bom_free_stdin_and_can_return_bom_json(self):
        code = ('import sys, json; payload = sys.stdin.buffer.read(); '
                'sys.stdout.buffer.write(bytes((239,187,191)) + '
                'json.dumps({"hex": payload.hex()}).encode())')
        for body in ('{"draft": true}', 'review request\n评审'):
            with self.subTest(body=body):
                result = g._cli([sys.executable, '-c', code], 'fixture', Path.cwd(), data=body)
                self.assertEqual(result['hex'], body.encode('utf-8').hex())


class ReviewSelectionTests(unittest.TestCase):
    def test_selects_by_execution_state_and_preserves_history_anchor(self):
        failed = dict(id=str(uuid4()), status='failed', created_at='2026-11-29T11:00:00+08:00')
        terminal = dict(id=str(uuid4()), status='terminated', created_at='2026-11-29T04:00:00Z')
        complete = dict(id=str(uuid4()), status='completed')
        active = dict(id=str(uuid4()), status='waiting_local_directory')
        cases = [
            ([], None, (g.REVIEW_UNCONFIRMED, None)),
            ([failed, complete], None, (None, complete)),
            ([failed, complete], failed['id'], (None, complete)),
            ([failed, complete, active], failed['id'], (None, active)),
            ([active, {**active, 'id': terminal['id'], 'status': 'queued'}], active['id'], (g.REVIEW_AMBIGUOUS, None)),
            ([complete, {**complete, 'id': terminal['id']}], complete['id'], (g.REVIEW_AMBIGUOUS, None)),
            ([failed, terminal], failed['id'], (None, terminal)),
            ([terminal, failed], None, (None, terminal)),
            ([complete], failed['id'], (g.REVIEW_UNCONFIRMED, None)),
            ([complete], 'not-an-id', (g.REVIEW_UNCONFIRMED, None)),
            ([complete, {**failed, 'id': 'not-an-id'}], None, (g.REVIEW_UNCONFIRMED, None)),
            ([complete, {**failed, 'status': 'unknown'}], None, (g.REVIEW_UNCONFIRMED, None)),
            ([complete, {**failed, 'status': []}], None, (g.REVIEW_UNCONFIRMED, None)),
            ([complete, dict(complete)], None, (g.REVIEW_UNCONFIRMED, None)),
        ]
        for rows, pin, expected in cases:
            with self.subTest(rows=rows, pin=pin):
                self.assertEqual(g._select_review_run(rows, pinned_id=pin), expected)


class DeliveryTests(unittest.TestCase):
    workflow = 'multica-github-delivery'
    repo = 'Fixture/TestRepo'
    base = 'approved-main'
    ws = 'a1111111-1111-1111-1111-111111111111'
    issue = 'b2222222-2222-2222-2222-222222222222'
    reviewer = 'c3333333-3333-3333-3333-333333333333'
    comment = 'd4444444-4444-4444-4444-444444444444'
    reply = 'e5555555-5555-5555-5555-555555555555'
    review_id = 'f6666666-6666-6666-6666-666666666666'
    server = 'https://multica.example.invalid/multica'

    def git(self, cwd, *args):
        return _git(cwd, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', *args)

    def setUp(self):
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('MULTICA_CLI_PATH', None)
        self.host = test_guides.GuideTests()
        self.addCleanup(self.host.doCleanups)
        self.host.setUp()
        self.profile = self.host.root
        fixture = Path(__file__).resolve().parents[1] / 'examples' / self.workflow
        for directory in ('workflow', 'task'):
            for f in (fixture / directory).glob('*.yaml'):
                shutil.copyfile(f, self.profile / directory / f.name)
        self.store = RunStore(self.profile)
        self.source = self.profile.parent / 'source'
        self.origin = self.profile.parent / 'remote.git'
        self.git(self.profile.parent, 'init', '--bare', '--object-format=sha1', str(self.origin))
        self.git(self.source, 'push', str(self.origin), f'HEAD:refs/heads/{self.base}')
        self.git(self.source, 'remote', 'add', 'origin', f'https://github.com/{self.repo}.git')
        self.policy = {'repository': self.repo, 'base_branch': self.base, 'reviewer_id': self.reviewer}
        self.scope = {'workspace_id': self.ws, 'workspace_slug': 'test', 'repository': self.repo, 'project_id': None}
        self.configure()
        self.head = self.rid = ''
        self.pr = {}
        self.text = None
        self.posts = []
        self.runs = []
        self.replies = []
        self.read_scopes = []
        self.push_count = 0
        self.drop_request_response = False
        self.drop_pr_response = False
        self.missing_request = False
        self.start_review_run = True
        self.patch('evolis.github_delivery._git', self.network_git)
        self.patch('evolis.github_delivery._gh', self.gh)
        self.patch('evolis.github_delivery._cli', self.mc)
        original = subprocess.run

        def route(argv, *args, **kwargs):
            if tuple(argv[-5:-3]) == ('issue', 'get'):
                ix = argv.index('--workspace-id')
                self.read_scopes.append(argv[ix + 1])
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(dict(
                    id=argv[-3], workspace_id=argv[ix + 1], project_id=None, identifier='TEST-2',
                    status='todo', description='body must not be written to Run state')).encode())
            return original(argv, *args, **kwargs)

        self.patch('evolis.multica_intake.subprocess.run', route)

    def patch(self, target, f):
        p = patch(target, side_effect=f)
        p.start()
        self.addCleanup(p.stop)

    def configure(self, scopes=None):
        d = self.profile / 'evolis'
        d.mkdir(exist_ok=True)
        (d / 'github-delivery.json').write_text(json.dumps(self.policy), encoding='utf-8')
        (d / 'multica.json').write_text(json.dumps({'scopes': [self.scope] if scopes is None else scopes,
                                                    'server_url': self.server, 'cli_profile': 'fixture'}), encoding='utf-8')

    @contextmanager
    def migrated_cli(self, provider):
        config = self.profile / 'evolis/integrations/multica.json'
        config.parent.mkdir()
        config.write_text(json.dumps({'enabled': True, 'default_connection': 'fixture', 'connections': {'fixture': {
            'label': 'Fixture', 'server_url': self.server, 'auth': {'type': 'cli_profile', 'cli_profile': 'fixture'},
        }}}), encoding='utf-8')
        observed = {}

        def cli(argv, label, cwd, data=None, *, child_env=None):
            self.assertEqual(argv[:5], ['multica', '--profile', 'fixture', '--server-url', self.server])
            observed.setdefault(label, []).append(child_env is not None and 'MULTICA_TOKEN' not in child_env)
            return provider(argv, label, cwd, data=data)

        with (patch.dict(os.environ, {'MULTICA_TOKEN': 'synthetic-ambient-token'}),
              patch('evolis.multica_integration._workspaces', return_value=[{'id': self.ws}]),
              patch.object(g, '_cli', side_effect=cli)):
            yield observed

    def network_git(self, cwd, *args):
        if args[0] in ('fetch', 'ls-remote', 'push') and 'origin' in args:
            if args[0] == 'push':
                self.push_count += 1
            args = tuple(str(self.origin) if arg == 'origin' else arg for arg in args)
        return self.git(cwd, *args)

    def gh(self, _cwd, path, *, body=None):
        if body is not None:
            self.assertTrue(body['draft'])
            self.assertEqual((body['head'], body['base']), (f'evolis/runs/{self.rid}', self.base))
            self.posts.append('draft')
            self.pr = {'number': 4, 'body': body['body'], 'draft': True, 'state': 'open', 'merged': False,
                       'head': {'sha': self.head, 'ref': body['head'], 'repo': {'full_name': self.repo}},
                       'base': {'sha': self.commit, 'ref': self.base, 'repo': {'full_name': self.repo}}}
            if self.drop_pr_response:
                raise g.WorkspaceError('fixture lost the Draft response')
        if '?' in path:
            return [self.pr] if self.pr else []
        return self.pr

    def mc(self, cmd, label, _cwd, data=None):
        self.assertIn(['--workspace-id', self.ws], [cmd[j:j + 2] for j in range(len(cmd))])
        if label == 'Multica reviewer Run read':
            return self.runs
        if label == 'Multica review request':
            self.posts.append('review')
            self.text = data if not self.missing_request else None
            if self.start_review_run and self.text:
                self.runs = [dict(id=self.review_id, issue_id=self.issue, workspace_id=self.ws,
                                  agent_id=self.reviewer, trigger_comment_id=self.comment, status='queued')]
            if self.drop_request_response:
                raise g.WorkspaceError('fixture lost the review response')
            return {'id': self.comment}
        root = {'id': self.comment, 'issue_id': self.issue, 'content': self.text} if self.text else None
        return ([] if root is None else [root]) + ([] if '--roots-only' in cmd else self.replies)

    def start(self):
        result = self.host.call('evolis_run', workflow_name=self.workflow)
        self.assertIn('run_id', result, result)
        self.rid = result['run_id']
        self.wsdir = Path(self.store.read(self.rid)['workspace']['worktree'])
        self.claim('intake')

    def claim(self, task):
        r = self.host.checkout(task, 'claim')
        self.assertTrue(r['accepted'], r)

    def tool(self, task, tool, **args):
        return self.host.call('evolis_task_tool', task_name=task, tool_name=tool, tool_args=args)

    def accept(self, task, response, *, success=True, meta=None, evidence=None):
        r = self.host.call('evolis_checkout', task_name=task, action='success',
                           metadata={'call_id': response['call_id'], **(meta or {})}, evidence=evidence or {})
        self.assertEqual(r['accepted'], success, r)

    def intake(self):
        self.start()
        b = self.tool('intake', 'evolis_multica_issue_bind', issue_url=f'{self.server}/test/issues/{self.issue}')
        self.assertEqual(b.get('workspace_id'), self.ws, b)
        details = self.tool('intake', 'evolis_multica_issue_details')
        self.assertEqual(details['issue_content']['description'], 'body must not be written to Run state')
        self.assertNotIn('body must not be written', json.dumps(self.store.read(self.rid)))
        self.accept('intake', details, meta={'issue_id': self.issue})

    def developed(self):
        self.intake()
        self.claim('prepare')
        p = self.tool('prepare', g.PREPARE)
        self.assertTrue(p.get('ready'), p)
        self.commit = p['base_sha']
        self.accept('prepare', p)
        self.claim('develop')
        filename = getattr(self, 'candidate_file', 'deliverable')
        data = getattr(self, 'candidate_content', b'tested\n')
        (self.wsdir / filename).write_bytes(data)
        self.git(self.wsdir, 'add', filename)
        self.git(self.wsdir, 'commit', '-m', 'candidate')
        self.head = self.git(self.wsdir, 'rev-parse', 'HEAD')
        result = self.tool('develop', g.CANDIDATE, head_sha=self.head)
        self.assertTrue(result.get('ready'), result)
        e = self.profile / 'evolis/evidence' / self.rid
        e.mkdir(parents=True)
        report = e / 'self-test.json'
        evidence = {'self_test': {'kind': 'file', 'ref': report.name}}
        for code, expected in ((1, False), (0, True)):
            report.write_text(json.dumps({'command': 'exact fixture byte comparison', 'exit_code': code,
                                           'head_sha': self.head}), encoding='utf-8')
            self.assertEqual((self.wsdir / filename).read_bytes(), data)
            self.accept('develop', result, success=expected, evidence=evidence)
        self.claim('publish')

    def publish(self, *, lose_draft=False):
        self.developed()
        self.drop_pr_response = lose_draft
        for _ in range(2):
            p = self.tool('publish', g.PUSH, head_sha=self.head)
            self.assertTrue(p.get('ready'), p)
        self.assertEqual(self.push_count, 1)
        d = self.tool('publish', g.DRAFT)
        if lose_draft:
            self.assertIn('error', d)
            d = self.tool('publish', g.DRAFT)
        self.assertTrue(d.get('ready'), d)
        self.assertEqual(self.posts, ['draft'])
        self.accept('publish', d)
        self.claim('review')

    def review_ok(self):
        self.drop_request_response = True
        self.assertIn('error', self.tool('review', g.REQUEST))
        req = self.tool('review', g.REQUEST)
        self.assertTrue(req.get('ready'), req)
        self.assertEqual(self.posts, ['draft', 'review'])
        r = self.tool('review', g.REVIEW)
        self.assertFalse(r['ready'])
        self.accept('review', r, success=False)
        wrong = 'a' * 40
        response = dict(id=self.reply, issue_id=self.issue, parent_id=self.comment, author_type='agent',
                        author_id=self.reviewer, source_task_id=self.review_id, content=f'PASS {wrong}\nEvidence: verified file.')
        self.replies = [response]
        self.assertFalse(self.tool('review', g.REVIEW)['ready'])
        response['content'] = f'PASS {self.head}\nEvidence: verified file.'
        self.runs = [{'id': self.review_id, 'issue_id': self.issue, 'workspace_id': self.ws,
                      'agent_id': self.reviewer, 'trigger_comment_id': self.comment, 'status': 'running'}]
        self.assertFalse(self.tool('review', g.REVIEW)['ready'])
        self.runs[0]['status'] = 'completed'
        review = self.tool('review', g.REVIEW)
        self.assertTrue(review.get('ready'), review)
        self.accept('review', review)
        self.claim('merge')

    def test_legacy_review_request_keeps_migrated_connection_environment(self):
        self.publish()
        with self.migrated_cli(self.mc) as observed:
            request = self.tool('review', g.REQUEST)
        self.assertTrue(request.get('ready'), request)
        self.assertEqual(observed['Multica review request'], [True])
        self.assertEqual(observed['Multica comment read'], [True, True])
        self.assertEqual(observed['Multica reviewer Run read'], [True])

    def merge_fixture(self):
        other = self.profile.parent / 'operator'
        self.git(self.profile.parent, 'clone', '--branch', self.base, str(self.origin), str(other))
        self.git(other, 'fetch', 'origin', self.pr['head']['ref'])
        self.git(other, 'merge', '--no-ff', '-m', 'operator fixture merge', 'FETCH_HEAD')
        merged = self.git(other, 'rev-parse', 'HEAD')
        self.git(other, 'push', 'origin', f'HEAD:refs/heads/{self.base}')
        self.pr.update(merged=True, merge_commit_sha=merged, state='closed', draft=False)
        return merged

    def test_same_run_fetch_publish_review_verify_cleanup(self):
        self.publish(lose_draft=True)
        self.review_ok()
        pending = self.tool('merge', g.LANDED)
        self.assertEqual(pending['state'], 'awaiting_human_merge')
        self.accept('merge', pending, success=False)
        self.assertTrue(self.wsdir.is_dir())
        merged = self.merge_fixture()
        landed = self.tool('merge', g.LANDED)
        self.assertEqual(landed.get('merge_sha'), merged, landed)
        self.accept('merge', landed)
        self.claim('cleanup')
        untracked = self.wsdir / 'owner-notes'
        untracked.touch()
        self.assertIn('preserved', self.tool('cleanup', g.CLEANUP)['error'])
        self.assertTrue(untracked.is_file())
        untracked.unlink()
        (self.source / '.git' / 'info' / 'exclude').write_text('scratch.log\n')
        ignored = self.wsdir / 'scratch.log'
        ignored.touch()
        self.assertIn('preserved', self.tool('cleanup', g.CLEANUP)['error'])
        self.assertTrue(ignored.is_file())
        ignored.unlink()
        cleanup = self.tool('cleanup', g.CLEANUP)
        self.assertTrue(cleanup.get('ready'), cleanup)
        self.assertFalse(self.wsdir.exists())
        self.assertTrue(self.source.is_dir())
        self.assertTrue((self.profile / 'evolis/evidence' / self.rid / 'self-test.json').is_file())
        self.accept('cleanup', cleanup)
        self.assertEqual(set(self.store.read(self.rid)['task_states'].values()), {'S'})

    def enable_fixture_merge(self):
        self.base = 'test/evolis-smoke-20261126-010701'
        seed = self.git(self.source, 'rev-parse', 'HEAD')
        self.git(self.source, 'push', str(self.origin), f'{seed}:refs/heads/{self.base}')
        self.candidate_file = 'evolis-smoke-fixture.txt'
        self.candidate_content = b''
        self.policy.update(base_branch=self.base, smoke_merge=dict(workspace_id=self.ws, issue_id=self.issue,
                                                                  base_sha=seed, empty_file=self.candidate_file))
        self.configure()

    def test_auto_merge_is_opt_in_exact_head_and_verified(self):
        self.enable_fixture_merge()
        self.publish()
        self.review_ok()
        self.pr.update(mergeable=True, node_id='PR_fixture')
        def ready(_cwd, node_id):
            self.assertEqual(node_id, 'PR_fixture')
            self.posts.append('ready')
            self.pr['draft'] = False
        def merge(_cwd, path, head):
            self.assertEqual(path, f'repos/{self.repo}/pulls/4')
            self.assertEqual(head, self.head)
            self.assertTrue(any(d['kind'] == 'delivery_write_intent' and d['tool_name'] == g.LANDED
                                for d in self.store.read(self.rid)['decisions']))
            self.posts.append('merge')
            return {'merged': True, 'sha': self.merge_fixture()}
        self.patch('evolis.github_delivery._ready_for_review', ready)
        self.patch('evolis.github_delivery._merge_exact', merge)
        landed = self.tool('merge', g.LANDED)
        self.assertTrue(landed.get('ready'), landed)
        again = self.tool('merge', g.LANDED)
        self.assertTrue(again.get('ready'), again)
        self.assertEqual(again['merge_sha'], landed['merge_sha'])
        self.assertEqual(self.posts, ['draft', 'review', 'ready', 'merge'])
        self.accept('merge', again)
        self.claim('cleanup')
        self.accept('cleanup', self.tool('cleanup', g.CLEANUP))
        self.assertEqual(set(self.store.read(self.rid)['task_states'].values()), {'S'})

    def test_smoke_scope_and_nonempty_candidate_are_rejected(self):
        self.enable_fixture_merge()
        self.intake()
        self.claim('prepare')
        self.policy['smoke_merge']['issue_id'] = self.reply
        self.configure()
        self.assertIn('one specific Multica issue', self.tool('prepare', g.PREPARE)['error'])
        self.policy['smoke_merge']['issue_id'] = self.issue
        self.configure()
        prepare = self.tool('prepare', g.PREPARE)
        self.accept('prepare', prepare)
        self.claim('develop')
        (self.wsdir / self.candidate_file).write_bytes(b'not allowed')
        self.git(self.wsdir, 'add', self.candidate_file)
        self.git(self.wsdir, 'commit', '-m', 'invalid')
        current = self.git(self.wsdir, 'rev-parse', 'HEAD')
        self.assertIn('policy-pinned empty regular file', self.tool('develop', g.CANDIDATE, head_sha=current)['error'])
        self.assertEqual(self.posts, [])

    def test_await_before_reviewer_run_is_discoverable(self):
        self.start_review_run = False
        self.publish()
        self.host.host._manager = SimpleNamespace(has_gateway_message_injector=True)
        self.host.host._gateway_injection_allowed = lambda: True
        req = self.tool('review', g.REQUEST)
        self.assertEqual(req['state'], 'review_run_unconfirmed')
        with patch.object(test_guides.plugin, '_host_call_ids', return_value={'turn_id': 'turn-initial'}):
            q = self.host.call('evolis_multica_review_await', task_name='review', request_call_id=req['call_id'])
        self.assertEqual(q.get('task_state'), 'Q', q)
        self.assertIsNone(q['review_run_id'])
        from evolis.external_await import ExternalAwait
        from evolis.session_binding import SessionBinding
        supervisor = ExternalAwait(SessionBinding(self.profile), self.host.host.inject_message, lambda: True)
        supervisor.sweep()
        self.assertEqual(self.store.read(self.rid)['task_states']['review'], 'Q')
        self.runs = [dict(id=self.review_id, issue_id=self.issue, workspace_id=self.ws,
                          agent_id=self.reviewer, trigger_comment_id=self.comment, status='completed')]
        supervisor.sweep()
        run = self.store.read(self.rid)
        finished = [d for d in run['decisions'] if d['kind'] == 'external_operation_finished']
        self.assertEqual([d['result']['review_run_id'] for d in finished], [self.review_id])
        self.assertEqual(run['task_states']['review'], 'R')
        self.assertEqual(self.posts, ['draft', 'review'])

    def queue_await(self):
        self.publish()
        # Simulate only the native host capability; use real registration and claim.
        self.host.host._manager = SimpleNamespace(has_gateway_message_injector=True)
        self.host.host._gateway_injection_allowed = lambda: True
        request = self.tool('review', g.REQUEST)
        self.assertTrue(request['ready'])
        with patch.object(test_guides.plugin, '_host_call_ids', return_value={'turn_id': 'turn-initial'}):
            refused = self.host.call('evolis_multica_review_await', task_name='review', request_call_id='wrong')
            self.assertIn('error', refused, refused)
            return self.host.call('evolis_multica_review_await', task_name='review', request_call_id=request['call_id'])

    def test_external_await_is_durable_and_wakes_original_session_once(self):
        q = self.queue_await()
        self.assertEqual(q.get('task_state'), 'Q', q)
        waiting = self.store.read(self.rid)
        from evolis.external_await import ExternalAwait
        from evolis.session_binding import SessionBinding
        def supervisor():
            return ExternalAwait(SessionBinding(self.profile), self.host.host.inject_message, lambda: True)
        worker = supervisor()
        worker.sweep()
        self.assertEqual(self.store.read(self.rid)['revision'], waiting['revision'])
        # A different provider run may answer, but cannot wake this claim.
        self.runs[0].update(id=self.reply, status='completed')
        worker.sweep()
        self.assertEqual(self.store.read(self.rid)['task_states']['review'], 'Q')
        self.assertEqual(self.host.host.sent, [])
        self.assertEqual(list(TrajectoryStore(self.profile).events(kind='child.span', run_id=self.rid)), [])
        worker.close()
        self.runs[0].update(id=self.review_id, status='completed')
        supervisor().sweep()  # New supervisor, persisted Q, no fresh user turn or request.
        resumed = self.store.read(self.rid)
        self.assertEqual(resumed['task_states']['review'], 'R')
        self.assertEqual(resumed['task_states']['merge'], 'C')
        self.assertEqual(resumed['control']['claims'], waiting['control']['claims'])
        self.assertEqual(resumed['control']['binding'], waiting['control']['binding'])
        self.assertEqual(self.posts, ['draft', 'review'])
        readback = self.host.call('evolis_list', instance='workflow_run', operation_id=q['operation_id'])
        self.assertEqual(readback['receipt']['result']['review_run_id'], self.review_id)
        msg, route = self.host.host.sent[0]
        self.assertEqual(route, 'route')
        self.assertIn('evolis_multica_review_read', self.host.hook(turn_id='turn-wake', user_message=msg))
        for handler in self.host.host.hooks['pre_llm_call']:
            verdict = handler(session_id='main', turn_id='turn-duplicate', user_message=msg)
            if verdict and verdict.get('action') == 'block':
                break
        else:
            self.fail('Duplicate wake token was not blocked')
        supervisor().sweep()
        self.assertEqual(len(self.host.host.sent), 1)
        rejected = self.tool('review', g.REVIEW)
        self.assertFalse(rejected['ready'])
        self.accept('review', rejected, success=False)
        self.assertEqual(self.store.read(self.rid)['task_states']['merge'], 'C')
        span, = TrajectoryStore(self.profile).events(kind='child.span', run_id=self.rid)
        self.assertEqual((span['payload']['role_run_id'], span['outcome']), (self.review_id, 'ok'))

    def test_await_follows_retry_but_read_requires_its_direct_reply(self):
        wait = self.queue_await()
        self.assertEqual(wait.get('task_state'), 'Q', wait)
        from evolis.external_await import ExternalAwait
        from evolis.session_binding import SessionBinding
        worker = ExternalAwait(SessionBinding(self.profile), self.host.host.inject_message, lambda: True)
        self.runs[0]['status'] = 'failed'
        retry = {**self.runs[0], 'id': str(uuid4()), 'status': 'running'}
        self.runs.append(retry)
        stale = dict(id=self.reply, issue_id=self.issue, parent_id=self.comment, author_type='agent',
                     author_id=self.reviewer, source_task_id=self.review_id,
                     content=f'FAIL {self.head}\nEvidence: local directory unavailable.')
        self.replies = [stale]
        worker.sweep()
        self.assertEqual(self.store.read(self.rid)['task_states']['review'], 'Q')
        retry['status'] = 'completed'
        worker.sweep()
        receipt = self.store.operation_receipt(self.store.read(self.rid), wait['operation_id'])['receipt']
        self.assertEqual(receipt['result']['review_run_id'], retry['id'])
        self.assertEqual(len(self.host.host.sent), 1)
        self.assertFalse(self.tool('review', g.REVIEW)['ready'])
        direct = {**stale, 'id': str(uuid4()), 'source_task_id': retry['id'],
                  'content': f'PASS {self.head}\nEvidence: ran the fixture.'}
        self.replies.append(direct)
        valid = direct['content']
        for verdict in ('CHANGES_REQUESTED', 'FAIL', 'BLOCKED', 'PASS'):
            for content in (f'{verdict} {self.head}\n{valid}', f'{valid}\n{verdict} {self.head}'):
                with self.subTest(verdict=verdict, content=content):
                    direct['content'] = content
                    self.assertEqual(self.tool('review', g.REVIEW)['state'], 'not_approved')
        direct['content'] = valid
        result = self.tool('review', g.REVIEW)
        self.assertTrue(result['ready'], result)
        self.assertEqual(result['reply_comment_id'], direct['id'])
        self.assertEqual(self.posts, ['draft', 'review'])
        span, = TrajectoryStore(self.profile).events(kind='child.span', run_id=self.rid)
        self.assertEqual(span['payload']['role_run_id'], retry['id'])

    def test_ambiguous_await_wakes_once_without_selecting_or_approving(self):
        wait = self.queue_await()
        self.assertEqual(wait.get('task_state'), 'Q', wait)
        from evolis.external_await import ExternalAwait
        from evolis.session_binding import SessionBinding
        worker = ExternalAwait(SessionBinding(self.profile), self.host.host.inject_message, lambda: True)
        self.runs.append({**self.runs[0], 'id': str(uuid4()), 'status': 'dispatched'})
        worker.sweep()
        worker.sweep()
        self.assertEqual(len(self.host.host.sent), 1)
        receipt = self.store.operation_receipt(self.store.read(self.rid), wait['operation_id'])['receipt']['result']
        self.assertEqual(receipt['state'], g.REVIEW_AMBIGUOUS)
        self.assertIsNone(receipt['review_run_id'])
        self.assertEqual(self.store.read(self.rid)['task_states']['review'], 'R')
        for row in self.runs:
            row['status'] = 'completed'
        result = self.tool('review', g.REVIEW)
        self.assertFalse(result['ready'])
        self.assertEqual(result['state'], g.REVIEW_AMBIGUOUS)
        self.assertEqual(list(TrajectoryStore(self.profile).events(kind='child.span', run_id=self.rid)), [])
        self.assertEqual(self.posts, ['draft', 'review'])

    def test_await_all_failures_reports_newest_failure_without_approval(self):
        wait = self.queue_await()
        self.assertEqual(wait.get('task_state'), 'Q', wait)
        from evolis.external_await import ExternalAwait
        from evolis.session_binding import SessionBinding
        worker = ExternalAwait(SessionBinding(self.profile), self.host.host.inject_message, lambda: True)
        self.runs[0].update(status='failed', created_at='2026-11-29T03:00:00Z')
        newer = {**self.runs[0], 'id': str(uuid4()), 'status': 'terminated', 'created_at': '2026-11-29T04:00:00Z'}
        self.runs.append(newer)
        worker.sweep()
        run = self.store.read(self.rid)
        self.assertEqual(run['task_states']['review'], 'R')
        receipt = self.store.operation_receipt(run, wait['operation_id'])['receipt']['result']
        self.assertEqual((receipt['review_run_id'], receipt['review_status']), (newer['id'], 'terminated'))
        result = self.tool('review', g.REVIEW)
        self.assertEqual((result['ready'], result['state']), (False, 'review_run_not_successful'))
        self.assertEqual(result['review_run_id'], newer['id'])
        span, = TrajectoryStore(self.profile).events(kind='child.span', run_id=self.rid)
        self.assertEqual((span['payload']['role_run_id'], span['outcome']), (newer['id'], 'interrupted'))
        self.assertEqual(self.posts, ['draft', 'review'])

    def test_external_await_survives_session_end_and_reconnect(self):
        q = self.queue_await()
        self.assertEqual(q.get('task_state'), 'Q', q)
        from evolis.external_await import ExternalAwait
        from evolis.session_binding import Caller, SessionBinding
        service = SessionBinding(self.profile)
        service.finalize_session('main', reason='exit')
        self.runs[0].update(id=self.review_id, status='completed')
        worker = ExternalAwait(service, self.host.host.inject_message, lambda: True)
        worker.sweep()
        self.assertEqual(self.store.read(self.rid)['task_states']['review'], 'Q')
        self.assertEqual(self.host.host.sent, [])
        service.run(Caller('main', 'new-route'), {'run_id': self.rid}, None)
        worker.sweep()
        resumed = self.store.read(self.rid)
        self.assertEqual(resumed['task_states']['review'], 'R')
        finished, = [d for d in resumed['decisions'] if d['kind'] == 'external_operation_finished']
        self.assertEqual(finished['operation_id'], q['operation_id'])
        self.assertEqual([route for _, route in self.host.host.sent], ['new-route'])
        self.assertEqual(self.posts, ['draft', 'review'])

    def test_external_await_fences_stop_during_provider_read(self):
        q = self.queue_await()
        self.assertEqual(q.get('task_state'), 'Q', q)
        from evolis.external_await import ExternalAwait
        from evolis.session_binding import SessionBinding
        def stop_before_response(root, snapshot, target):
            self.store.set_execution(self.rid, allowed=False)
            return {**target, 'review_status': 'completed'}
        ExternalAwait(SessionBinding(self.profile), self.host.host.inject_message, lambda: True,
                      observe=stop_before_response).sweep()
        stopped = self.store.read(self.rid)
        self.assertEqual(stopped['task_states']['review'], 'Q')
        self.assertFalse(stopped['control']['execution_allowed'])
        self.assertFalse(self.host.host.sent)
        self.assertEqual(self.posts, ['draft', 'review'])

    def test_refused_wake_does_not_throttle_a_different_host(self):
        q = self.queue_await()
        self.assertEqual(q.get('task_state'), 'Q', q)
        from evolis.external_await import ExternalAwait
        from evolis.query import Queries
        from evolis.session_binding import SessionBinding
        service = SessionBinding(self.profile)
        self.runs[0]['status'] = 'completed'
        ExternalAwait(service, lambda *a, **kw: False, lambda: True).sweep()
        ExternalAwait(service, self.host.host.inject_message, lambda: True).sweep()
        self.assertEqual(len(self.host.host.sent), 1)
        rows = Queries(self.profile).events(self.rid, 'review')['events']
        self.assertEqual([r['decision']['status'] for r in rows if r['kind'] == 'external_wake_attempt'],
                         ['refused', 'scheduled'])
        complete = next(r['decision'] for r in rows if r['kind'] == 'external_operation_finished')
        self.assertEqual(complete['operation_id'], q['operation_id'])
        self.assertNotIn('target', complete)
        self.assertEqual(self.posts, ['draft', 'review'])

    def test_classified_push_timeout_can_retry_once_create_only(self):
        self.developed()
        git = g._git
        pushes = []
        def fail_once(cwd, *argv):
            if argv[0] == 'push':
                pushes.append(argv)
                if len(pushes) == 1:
                    with patch.object(workspace.subprocess, 'run', side_effect=subprocess.TimeoutExpired(['private-command'], 30)):
                        workspace._git(cwd, *argv)
            return git(cwd, *argv)
        with patch.object(g, '_git', fail_once):
            with patch.object(test_guides.plugin, '_host_call_ids', return_value={'turn_id': 'push-turn'}):
                first = self.tool('publish', g.PUSH, head_sha=self.head)
            self.assertIn('error', first)
            again = self.tool('publish', g.PUSH, head_sha=self.head)
            self.assertTrue(again.get('ready'), again)
        self.assertEqual(first['git_failure'], {'kind': 'timeout', 'command': 'push'})
        self.assertEqual(len(pushes), 2)
        self.assertEqual(pushes[0], pushes[1])
        self.assertTrue(any(s.startswith('--force-with-lease=refs/heads/evolis/runs/') and s.endswith(':') for s in pushes[1]))
        intents = [d for d in self.store.read(self.rid)['decisions'] if d['kind'] == 'delivery_write_intent']
        self.assertEqual(intents[-1]['retry_of'], first['call_id'])
        records = [d for d in self.store.read(self.rid)['decisions'] if d.get('call_id') == first['call_id']]
        self.assertEqual([d['kind'] for d in records], [
            'task_tool_started', 'delivery_write_intent', 'task_tool_finished',
        ])
        self.assertTrue(all(d['turn_id'] == 'push-turn' and d['tool_name'] == g.PUSH for d in records))
        self.assertEqual(records[-1]['error_kind'], 'timeout_or_hang')

    def test_scoped_upload_from_multica_needs_no_reviewer_or_pr(self):
        self.base = 'test/evolis-upload-20261126-000000'
        seed = self.git(self.source, 'rev-parse', 'HEAD')
        self.git(self.source, 'push', str(self.origin), f'{seed}:refs/heads/{self.base}')
        self.candidate_file = 'evolis-upload-test.txt'
        self.candidate_content = b''
        self.policy = {'repository': self.repo, 'base_branch': self.base,
                       'smoke_push': {'workspace_id': self.ws, 'issue_id': self.issue,
                                      'base_sha': seed, 'empty_file': self.candidate_file}}
        self.configure()
        self.workflow = 'multica-github-upload'
        self.developed()
        push = self.tool('publish', g.PUSH, head_sha=self.head)
        self.assertTrue(push.get('upload_only'), push)
        self.accept('publish', push)
        self.assertEqual(self.store.read(self.rid)['task_states'], dict.fromkeys(('intake', 'prepare', 'develop', 'publish'), 'S'))
        self.assertEqual(self.git(self.origin, 'rev-parse', 'refs/heads/' + push['branch']), self.head)
        self.assertEqual(self.git(self.origin, 'rev-parse', 'refs/heads/' + self.base), seed)
        self.assertEqual(self.posts, [])

    def test_url_never_falls_back_to_another_workspace(self):
        self.configure([{**self.scope, 'workspace_slug': 'polaris'}])
        self.start()
        deny = self.tool('intake', 'evolis_multica_issue_bind', issue_url=f'{self.server}/test/issues/{self.issue}')
        self.assertIn('slug test is not uniquely authorized', deny['error'])
        self.assertEqual(self.read_scopes, [])
        foreign = self.tool('intake', 'evolis_multica_issue_bind', issue_url=f'https://wrong.example.invalid/multica/test/issues/{self.issue}')
        self.assertIn('outside the configured server', foreign['error'])
        self.assertEqual(self.read_scopes, [])
        self.configure([self.scope, {**self.scope, 'workspace_id': self.reviewer}])
        self.assertIn('not uniquely authorized', self.tool('intake', 'evolis_multica_issue_bind',
                      issue_url=f'{self.server}/test/issues/{self.issue}')['error'])
        self.assertEqual(self.read_scopes, [])

    def test_unknown_review_write_is_not_posted_again(self):
        self.publish()
        self.drop_request_response = self.missing_request = True
        self.assertIn('error', self.tool('review', g.REQUEST))
        self.assertIn('No repost', self.tool('review', g.REQUEST)['error'])
        self.assertEqual(self.posts, ['draft', 'review'])

    def test_prepare_config_missing_is_retryable_on_the_same_claim(self):
        self.intake()
        self.claim('prepare')
        (self.profile / 'evolis/github-delivery.json').unlink()
        pending = self.tool('prepare', g.PREPARE)
        self.assertEqual((pending.get('ready'), pending.get('state')), (False, 'configuration_required'), pending)
        self.accept('prepare', pending, success=False)
        self.assertEqual(self.store.read(self.rid)['task_states']['prepare'], 'R')
        self.configure()
        prepared = self.tool('prepare', g.PREPARE)
        self.assertTrue(prepared.get('ready'), prepared)
        self.accept('prepare', prepared)

    def test_prepare_can_repeat_after_switch_without_changing_the_base(self):
        self.intake()
        self.claim('prepare')
        initial = self.git(self.wsdir, 'rev-parse', 'HEAD')
        mover = self.profile.parent / 'mover'
        self.git(self.profile.parent, 'clone', '--branch', self.base, str(self.origin), str(mover))
        self.git(mover, 'commit', '--allow-empty', '-m', 'new remote base')
        newer = self.git(mover, 'rev-parse', 'HEAD')
        self.assertNotEqual(initial, newer)
        self.git(mover, 'push', 'origin', f'HEAD:refs/heads/{self.base}')
        first = self.tool('prepare', g.PREPARE)
        self.assertEqual(first.get('base_sha'), newer, first)
        second = self.tool('prepare', g.PREPARE)
        self.assertEqual(second.get('base_sha'), newer, second)
        self.accept('prepare', second)

    def test_prepare_does_not_change_fetch_head(self):
        self.intake()
        self.claim('prepare')
        fetch_head = Path(self.git(self.wsdir, 'rev-parse', '--path-format=absolute', '--git-path', 'FETCH_HEAD'))
        fetch_head.write_text('other Run may overwrite FETCH_HEAD\n', encoding='utf-8')
        p = self.tool('prepare', g.PREPARE)
        self.assertTrue(p.get('ready'), p)
        self.assertEqual(fetch_head.read_text(encoding='utf-8'), 'other Run may overwrite FETCH_HEAD\n')

    def test_comment_without_matching_reviewer_run_is_not_delivery(self):
        self.publish()
        self.start_review_run = False
        request = self.tool('review', g.REQUEST)
        self.assertEqual((request.get('ready'), request.get('state')), (False, 'review_run_unconfirmed'), request)
        self.assertEqual(request.get('trigger_comment_id'), self.comment)
        self.assertEqual(self.posts, ['draft', 'review'])
        unknown = self.tool('review', g.REVIEW)
        self.assertEqual(unknown.get('state'), 'review_run_unconfirmed', unknown)
        self.runs = [dict(id=self.review_id, issue_id=self.issue, workspace_id=self.ws,
                          agent_id=self.reviewer, trigger_comment_id=self.comment, status='queued')]
        queued = self.tool('review', g.REQUEST)
        self.assertEqual((queued.get('ready'), queued.get('review_run_id')), (True, self.review_id), queued)
        self.assertEqual(self.posts, ['draft', 'review'])

    def test_cleanup_recovers_after_remove_succeeded_but_receipt_failed(self):
        self.publish()
        self.review_ok()
        self.merge_fixture()
        self.accept('merge', self.tool('merge', g.LANDED))
        self.claim('cleanup')
        real_git = self.network_git

        def lose_remove_reply(cwd, *args):
            out = real_git(cwd, *args)
            if args[:2] == ('worktree', 'remove'):
                raise g.WorkspaceError('fixture lost the removal response')
            return out

        with patch('evolis.github_delivery._git', side_effect=lose_remove_reply):
            self.assertIn('lost', self.tool('cleanup', g.CLEANUP)['error'])
        self.assertFalse(self.wsdir.exists())
        recovered = self.tool('cleanup', g.CLEANUP)
        self.assertTrue(recovered.get('ready'), recovered)
        self.accept('cleanup', recovered)
        self.assertEqual(set(self.store.read(self.rid)['task_states'].values()), {'S'})

    def test_target_and_candidate_drift_refuse_push(self):
        self.developed()
        self.git(self.wsdir, 'commit', '--allow-empty', '-m', 'untested later head')
        other = self.git(self.wsdir, 'rev-parse', 'HEAD')
        self.assertIn('Checkout', self.tool('publish', g.PUSH, head_sha=other)['error'])
        self.assertEqual(self.push_count, 0)
        self.git(self.wsdir, 'switch', '--detach', self.head)
        self.git(self.wsdir, 'push', str(self.origin), f'{self.head}:refs/heads/{self.base}')
        self.assertIn('branch moved', self.tool('publish', g.PUSH, head_sha=self.head)['error'])
        self.assertEqual(self.push_count, 0)

    def test_declared_merge_without_landed_git_commit_keeps_worktree(self):
        self.publish()
        self.review_ok()
        self.pr.update(merged=True, state='closed', merge_commit_sha=self.head)
        reply = self.tool('merge', g.LANDED)
        self.assertIn('error', reply)
        self.accept('merge', reply, success=False)
        self.assertTrue(self.wsdir.is_dir())
