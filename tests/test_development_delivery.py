"""Native registry workflow over real local Git and simulated provider JSON."""
import json
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs
from uuid import uuid4

import test_github_delivery
import test_guides
from evolis import development_delivery as d
from evolis import github_delivery as g
from evolis.external_await import ExternalAwait
from evolis.session_binding import SessionBinding


class DevelopmentDeliveryTests(unittest.TestCase):
    def setUp(self):
        fixture = test_github_delivery.DeliveryTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.f = fixture
        fixture.workflow = d.WORKFLOW
        example = Path(__file__).resolve().parents[1] / 'examples' / d.WORKFLOW
        for group in ('workflow', 'task'):
            for path in (example / group).glob('*.yaml'):
                shutil.copyfile(path, fixture.profile / group / path.name)
        self.assignee = str(uuid4())
        self.pr = {}
        self.comments = []
        self.runs = []
        self.updates = []
        self.posts = 0
        self.issue = {'id': fixture.issue, 'project_id': None, 'workspace_id': fixture.ws,
                      'assignee_id': None, 'status': 'todo'}
        self.base = fixture.git(fixture.source, 'rev-parse', 'HEAD')
        self.policy = {'repository': fixture.repo, 'base_branch': fixture.base, 'workspace_id': fixture.ws,
                       'issue_id': fixture.issue, 'assignee_id': self.assignee, 'reviewer_id': fixture.reviewer,
                       'intake_from': ['todo'], 'active_status': 'in_progress', 'review_status': 'in_review',
                       'done_status': 'done', 'allow_reviewer_merge': True}
        self.configure()
        fixture.patch('evolis.development_delivery._git', fixture.network_git)
        fixture.patch('evolis.github_delivery._gh', self.github)
        fixture.patch('evolis.github_delivery._cli', self.multica)

    def configure(self):
        (self.f.profile / 'evolis/development-delivery.json').write_text(json.dumps(self.policy), encoding='utf-8')

    def github(self, cwd, path, *, body=None):
        if body is not None:
            self.assertEqual((body['draft'], body['base'], body['head']), (False, self.f.base, self.branch))
            self.posts += 1
            self.pr = dict(number=4, state='open', draft=False, body=body['body'], merged=False,
                           base={'ref': self.f.base, 'repo': {'full_name': self.f.repo}},
                           head={'ref': self.branch, 'repo': {'full_name': self.f.repo}})
        if self.pr and self.pr['state'] == 'open':
            self.pr['head']['sha'] = self.f.git(self.f.origin, 'rev-parse', 'refs/heads/' + self.branch)
        if '?' in path:
            self.assertEqual(parse_qs(path.split('?')[1])['base'], [self.f.base])
            return [self.pr] if self.pr else []
        self.assertTrue(self.pr)
        return self.pr

    def multica(self, argv, label, cwd, data=None):
        if 'agent' in argv:
            self.assertEqual(argv[argv.index('agent') + 1:][:2], ['get', self.f.reviewer])
            return {'id': self.f.reviewer, 'workspace_id': self.f.ws, 'archived_at': None}
        cmd = argv[argv.index('issue') + 1:]
        if cmd[0] == 'get':
            return dict(self.issue)
        if cmd[0] == 'update':
            self.assertEqual(cmd[1], self.f.issue)
            self.assertIn('--no-start', cmd)
            self.updates.append(cmd[cmd.index('--status') + 1])
            self.issue['status'] = self.updates[-1]
            if '--assignee-id' in cmd:
                self.issue['assignee_id'] = cmd[cmd.index('--assignee-id') + 1]
            return dict(self.issue)
        if cmd[0] == 'runs':
            return list(self.runs)
        if cmd[:2] == ['comment', 'list']:
            if '--thread' in cmd:
                tid = cmd[cmd.index('--thread') + 1]
                return [r for r in self.comments if r['id'] == tid or r.get('parent_id') == tid]
            return list(self.comments)
        self.assertEqual(cmd[:3], ['comment','add',self.f.issue])
        comment = dict(id=str(uuid4()), issue_id=self.f.issue, content=data, parent_id=None)
        self.comments.append(comment)
        if data and data.startswith('[@Reviewer]'):
            self.runs.append(dict(id=str(uuid4()), issue_id=self.f.issue, workspace_id=self.f.ws,
                                  agent_id=self.f.reviewer, trigger_comment_id=comment['id'], status='queued'))
        return comment

    def start(self):
        f = self.f
        f.start()
        self.assertEqual(f.wsdir.name, 'TestRepo')
        self.assertEqual(f.wsdir.parent.name, f.rid)
        intake = f.tool('intake', 'evolis_multica_issue_bind', issue_url=f'{f.server}/test/issues/{f.issue}')
        self.assertEqual(intake['issue_id'], f.issue)
        desc = f.tool('intake', 'evolis_multica_issue_details')
        self.assertIn('description', desc['issue_content'])

    def test_legacy_intake_keeps_migrated_connection_environment_on_all_calls(self):
        self.start()
        with self.f.migrated_cli(self.multica) as observed:
            intake = self.f.tool('intake', d.ACCEPT)
        self.assertTrue(intake.get('ready'), intake)
        self.assertEqual(self.updates, ['in_progress'])
        for label, count in (('Multica reviewer identity read', 1), ('Multica issue read', 2),
                             ('Multica issue update', 1), ('Multica comment write', 1), ('Multica comment read', 2)):
            with self.subTest(operation=label):
                self.assertEqual(observed[label], [True] * count)

    def advance(self):
        f = self.f
        self.start()
        accepted = f.tool('intake', d.ACCEPT)
        self.assertTrue(accepted.get('ready'), accepted)
        self.branch = accepted['branch']
        self.assertRegex(self.branch, r'^work-evolis-TEST-2-\d{14}$')
        self.assertEqual(f.tool('intake', d.ACCEPT)['comment_id'], accepted['comment_id'])
        f.accept('intake', accepted)
        f.claim('prepare')
        prepared = f.tool('prepare', d.PREPARE)
        self.assertTrue(prepared.get('ready'), prepared)
        self.assertEqual(f.git(f.wsdir, 'branch', '--show-current'), self.branch)
        self.assertEqual(f.tool('prepare', d.PREPARE)['branch'], self.branch)
        f.accept('prepare', prepared)
        f.claim('develop')
        old = self.edit(b'first candidate\n')
        candidate = f.tool('develop', g.CANDIDATE, head_sha=old)
        self.assertTrue(candidate.get('ready'), candidate)
        self.ev = f.profile / 'evolis/evidence' / f.rid
        self.ev.mkdir(parents=True)
        self.report('self-test.json', old)
        f.accept('develop', candidate, evidence={'self_test': {'kind': 'file', 'ref': 'self-test.json'}})
        f.claim('publish')
        pub = f.tool('publish', d.PUBLISH)
        self.assertTrue(pub.get('ready'), pub)
        self.assertEqual(f.tool('publish', d.PUBLISH)['pr_number'], pub['pr_number'])
        f.accept('publish', pub)
        f.claim('review')
        return old

    def edit(self, content):
        f = self.f
        (f.wsdir / 'deliverable.txt').write_bytes(content)
        f.git(f.wsdir, 'add', 'deliverable.txt')
        f.git(f.wsdir, 'diff', '--cached', '--check')
        f.git(f.wsdir, 'commit', '-m', 'Develop fixture')
        self.assertEqual((f.wsdir / 'deliverable.txt').read_bytes(), content)
        return f.git(f.wsdir, 'rev-parse', 'HEAD')

    def report(self, name, head):
        (self.ev / name).write_text(json.dumps({'head_sha': head, 'exit_code': 0,
                                               'command': 'git diff --cached --check and exact payload comparison'}), encoding='utf-8')

    def reply(self, text):
        r = self.runs[-1]
        r['status'] = 'completed'
        self.comments.append(dict(id=str(uuid4()), parent_id=r['trigger_comment_id'], issue_id=self.f.issue,
                                  author_type='agent', author_id=self.f.reviewer, source_task_id=r['id'], content=text))

    def await_review(self):
        f = self.f
        request = f.tool('review', g.REQUEST)
        self.assertTrue(request.get('ready'), request)
        f.host.host._manager = SimpleNamespace(has_gateway_message_injector=True)
        f.host.host._gateway_injection_allowed = lambda: True
        with patch.object(test_guides.plugin, '_host_call_ids', return_value={'turn_id': str(uuid4())}):
            queued = f.host.call(g.REVIEW_AWAIT, task_name='review', request_call_id=request['call_id'])
        self.assertEqual(queued.get('task_state'), 'Q', queued)
        return request

    def sweep(self):
        f = self.f
        service = SessionBinding(f.profile)
        ExternalAwait(service, f.host.host.inject_message, lambda: True).sweep()
        self.assertEqual(f.store.read(f.rid)['task_states']['review'], 'R')

    def merge(self, head):
        f = self.f
        # The fake external reviewer lands a real Git commit on a local remote.
        with tempfile.TemporaryDirectory() as dirname:
            temp = Path(dirname)
            f.git(temp, 'clone', '--branch', f.base, str(f.origin), '.')
            f.git(temp, 'fetch', 'origin', 'refs/heads/' + self.branch)
            self.assertEqual(f.git(temp, 'rev-parse', 'FETCH_HEAD'), head)
            f.git(temp, 'merge', '--no-ff', '-m', 'Review fixture merge', 'FETCH_HEAD')
            sha = f.git(temp, 'rev-parse', 'HEAD')
            f.git(temp, 'push', 'origin', f'HEAD:refs/heads/{f.base}')
        self.pr.update(state='closed', merged=True, merge_commit_sha=sha)
        return sha

    def test_seven_native_checkouts_revision_loop_actual_git_and_scoped_cleanup(self):
        f = self.f
        old = self.advance()
        first = self.await_review()
        self.reply(f'BLOCKED {old}\nThe original environment was unavailable.')
        self.runs[-1]['status'] = 'failed'
        retry = {**self.runs[-1], 'id': str(uuid4()), 'status': 'waiting_local_directory'}
        self.runs.append(retry)
        self.reply(f'CHANGES_REQUESTED {old}\nAdjust the output.')
        self.sweep()
        feedback = f.tool('review', g.REVIEW)
        self.assertEqual(feedback.get('state'), 'changes_requested', feedback)
        self.assertEqual(feedback['review_run_id'], retry['id'])
        self.assertNotIn('Adjust the output.', json.dumps(f.store.read(f.rid)))
        f.accept('review', feedback, success=False)
        new = self.edit(b'corrected candidate\n')
        self.report('review-'+new+'.json', new)
        update = f.tool('review', d.UPDATE, head_sha=new)
        self.assertTrue(update.get('ready'), update)
        self.assertEqual(update['pr_number'], 4)
        second = self.await_review()
        self.assertNotEqual(first['trigger_comment_id'], second['trigger_comment_id'])
        merged = self.merge(new)
        self.reply(f'MERGED {new} {merged}\nEvidence: exact head and verified merge.')
        self.sweep()
        self.assertEqual(len(f.host.host.sent), 2)
        review = f.tool('review', g.REVIEW)
        self.assertEqual(review.get('merge_sha'), merged, review)
        f.accept('review', review)
        f.claim('cleanup')
        (f.wsdir / 'keep.local').write_text('preserve unsaved files')
        bad = f.tool('cleanup', d.CLEANUP)
        self.assertIn('error', bad)
        self.assertTrue((f.wsdir / 'keep.local').is_file())
        self.assertEqual(f.git(f.origin, 'rev-parse', 'refs/heads/'+self.branch), new)
        (f.wsdir / 'keep.local').unlink()
        cleaned = f.tool('cleanup', d.CLEANUP)
        self.assertTrue(cleaned.get('ready'), cleaned)
        self.assertTrue(f.tool('cleanup', d.CLEANUP).get('ready'))
        f.accept('cleanup', cleaned)
        f.claim('close')
        final = f.tool('close', d.CLOSE)
        self.assertEqual(final.get('status'), 'done', final)
        self.assertEqual(f.tool('close', d.CLOSE)['comment_id'], final['comment_id'])
        f.accept('close', final)
        s = f.store.read(f.rid)
        self.assertEqual(list(s['task_states'].values()), ['S']*7)
        self.assertEqual(self.posts, 1)
        self.assertEqual(len(self.runs), 3)
        self.assertEqual(len(self.comments), 7)
        self.assertEqual(self.updates, ['in_progress', 'in_review', 'done'])
        self.assertFalse(f.wsdir.parent.exists())
        self.assertTrue(self.ev.is_dir())
        self.assertEqual(f.git(f.source, 'branch', '--list', self.branch), '')
        self.assertEqual(f.git(f.origin, 'branch', '--list', self.branch), '')
        self.assertEqual(f.git(f.origin, 'rev-parse', 'refs/heads/' + f.base), merged)

    def test_disabled_policy_or_conflicting_assignee_makes_no_remote_writes(self):
        self.start()
        self.policy['allow_reviewer_merge'] = False
        self.configure()
        self.assertIn('error', self.f.tool('intake', d.ACCEPT))
        self.policy['allow_reviewer_merge'] = True
        self.configure()
        self.issue['assignee_id'] = self.f.reviewer
        self.assertIn('conflicting', self.f.tool('intake', d.ACCEPT)['error'])
        self.assertEqual((self.updates, self.comments, self.posts), ([], [], 0))

    def test_wrong_head_merge_claim_does_not_unlock_cleanup(self):
        old = self.advance()
        self.await_review()
        self.reply(f'MERGED {"a"*40} {"b"*40}\nEvidence: wrong head.')
        self.sweep()
        result = self.f.tool('review', g.REVIEW)
        self.assertEqual(result.get('state'), 'unverified_review_verdict', result)
        self.f.accept('review', result, success=False)
        self.assertEqual(self.f.store.read(self.f.rid)['task_states']['cleanup'], 'C')
        self.assertEqual(self.issue['status'], 'in_review')

    def test_reports_moved_base_and_updates_original_pr_without_rewriting_history(self):
        f = self.f
        old = self.advance()
        self.await_review()
        with tempfile.TemporaryDirectory() as dirname:
            temp = Path(dirname)
            f.git(temp, 'clone', '--branch', f.base, str(f.origin), '.')
            (temp / 'base-only.txt').write_bytes(b'outside Run\n')
            f.git(temp, 'add', 'base-only.txt')
            f.git(temp, 'commit', '-m', 'Advance approved target')
            changed = f.git(temp, 'rev-parse', 'HEAD')
            f.git(temp, 'push', 'origin', f'HEAD:refs/heads/{f.base}')
        self.reply(f'BASE_CHANGED {old}\nNew base {changed}.')
        self.sweep()
        review = f.tool('review', g.REVIEW)
        self.assertEqual(review.get('state'), 'base_changed', review)
        f.git(f.wsdir, 'fetch', str(f.origin), 'refs/heads/' + f.base)
        f.git(f.wsdir, 'merge', '--no-ff', '-m', 'Integrate checked base', 'FETCH_HEAD')
        new = f.git(f.wsdir, 'rev-parse', 'HEAD')
        self.report('review-'+new+'.json', new)
        revised = f.tool('review', d.UPDATE, head_sha=new)
        self.assertEqual((revised.get('pr_number'), revised.get('base_sha')), (4, changed), revised)
        self.assertEqual(self.posts, 1)

    def test_reported_merge_not_on_github_cannot_close_original_issue(self):
        head = self.advance()
        self.await_review()
        self.reply(f'MERGED {head} {"b"*40}\nEvidence: reported but not landed.')
        self.sweep()
        result = self.f.tool('review', g.REVIEW)
        self.assertIn('does not match', result['error'])
        self.f.accept('review', result, success=False)
        self.assertEqual(self.f.store.read(self.f.rid)['task_states']['close'], 'C')
        self.assertEqual(self.issue['status'], 'in_review')
