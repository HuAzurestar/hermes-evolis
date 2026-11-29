import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch, call

from evolis import release_promotion as promotion
from evolis.task_tools import preflight_task_tool
from evolis.workspace import WorkspaceError


class ReleasePromotionTests(unittest.TestCase):
    def git(self, *args):
        return subprocess.check_output(['git', *args], cwd=self.work, text=True, stderr=subprocess.PIPE).strip()

    def version(self, version):
        (self.work / 'pyproject.toml').write_text(f'[project]\nname = "fixture"\nversion = "{version}"\n')

    def commit(self, message):
        self.git('add', '.')
        self.git('commit', '-m', message)
        return self.git('rev-parse', 'HEAD')

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name).resolve() / 'work'
        self.work.mkdir()
        self.git('init', '-b', 'develop')
        self.git('config', 'user.name', 'Fixture')
        self.git('config', 'user.email', 'fixture@example.invalid')
        self.git('init', '--bare', str(Path(tmp.name) / 'origin.git'))
        self.git('remote', 'add', 'origin', str(Path(tmp.name) / 'origin.git'))
        self.version('0.2.10')
        (self.work / 'shared.txt').write_text('common\n')
        self.commit('base')
        self.source = 'release-20261129035249-736'
        self.tag = '0.2.10.20261129035249.736'
        self.git('switch', '-c', self.source)
        self.version('0.2.10.post20261129035249+g736')
        (self.work / 'shared.txt').write_text('from heat\n')
        self.heat = self.commit('heat')
        self.git('tag', '-a', self.tag, '-m', 'fixed heat tag')
        self.git('push', 'origin', self.source, self.tag)
        self.git('switch', 'develop')
        self.version('0.2.11')
        (self.work / 'shared.txt').write_text('from develop\n')
        self.base = self.commit('advance develop')
        self.git('push', 'origin', 'develop')

    def test_real_conflict_resolution_tag_race_and_ancestry(self):
        with self.assertRaisesRegex(WorkspaceError, 'not present'):
            promotion.prepare(self.work, 'owner/repo', 'release-20261129035249-737', 'develop')
        plan = promotion.prepare(self.work, 'owner/repo', self.source, 'develop')
        self.assertIn('shared.txt', plan['conflicts'])
        self.assertEqual((plan['source_sha'], plan['base_sha'], plan['version']), (self.heat, self.base, '0.2.12'))
        with self.assertRaisesRegex(WorkspaceError, 'conflict resolution'):
            promotion.validate_head(self.work, plan)
        self.version(plan['version'])
        (self.work / 'shared.txt').write_text('both changes\n')
        head = self.commit('resolve conflict and bump preview')
        tree = self.git('rev-parse', 'HEAD^{tree}')
        self.assertEqual(promotion.validate_head(self.work, plan), (head, tree))
        self.assertEqual(promotion.tag_commit(self.work, self.tag), self.heat)
        self.git('tag', plan['version'])
        self.git('push', 'origin', plan['version'])
        with self.assertRaisesRegex(WorkspaceError, 'occupied'):
            promotion.validate_head(self.work, plan)
        self.assertEqual(self.git('ls-remote', 'origin', 'refs/heads/' + self.source).split()[0], self.heat)

    def test_version_and_preflight_do_not_accept_other_targets_or_workflows(self):
        self.assertEqual(promotion.select_version('0.2', 'main', {'0.3', 'latest', self.tag}), '0.4')
        with self.assertRaisesRegex(WorkspaceError, 'occupied'):
            promotion.select_version('0.2.11', 'develop', {'0.2.12'})
        self.assertIsNotNone(preflight_task_tool('evolis-development', 'prepare-promote', promotion.PREPARE, 'git'))
        self.assertIsNone(preflight_task_tool(promotion.WORKFLOW, 'prepare-promote', promotion.PREPARE, 'git'))

    def test_real_merge_landing_with_simulated_github(self):
        repo = promotion.EVOLIS_REPO
        plan = promotion.prepare(self.work, repo, self.source, 'develop')
        self.version(plan['version'])
        (self.work / 'shared.txt').write_text('combined\n')
        head = self.commit('resolve and bump')
        tree = self.git('rev-parse', 'HEAD^{tree}')
        self.git('push', 'origin', plan['branch'])
        snapshot = {'task_states': {promotion.STAGES[promotion.PREPARE]: 'S'}, 'decisions': []}
        def record(tool, result, success):
            task = promotion.STAGES[tool]
            call = f'call-{len(snapshot["decisions"])}'
            snapshot['decisions'].append(dict(kind='task_tool_finished', tool_name=tool, status='ok', call_id=call, result=result))
            if success:
                snapshot['task_states'][task] = 'S'
                snapshot['decisions'].append(dict(kind='checkout', task_name=task, action='success', to='S',
                                                  metadata={'call_id': call}))
        record(promotion.PREPARE, plan, True)
        number = 9
        pr = {'number': number, 'state': 'open', 'merged': False,
              'head': {'sha': head, 'ref': plan['branch'], 'repo': {'full_name': repo}},
              'base': {'sha': self.base, 'ref': 'develop', 'repo': {'full_name': repo}}}
        def stage(tool, args):
            return promotion.execute(None, snapshot, self.work, tool, args, lambda **_: None)
        with (patch.object(promotion, 'github_origin', return_value=('fixture', repo)),
              patch.object(promotion.gh, '_origin'), patch.object(promotion.gh, '_gh', return_value=pr),
              patch.object(promotion, 'test_candidate') as test,
              patch('evolis.builtin_pipeline._release_ci', return_value={'id': 5, 'status': 'completed', 'conclusion': 'success'}),
              patch.object(promotion, 'check_ci_tree') as ci_tree):
            with self.assertRaisesRegex(WorkspaceError, 'full suite'):
                stage(promotion.VERIFY, {'pr_number': number})
            tested = stage(promotion.VERIFY, {})
            test.assert_called_once_with(self.work, head)
            record(promotion.VERIFY, {**tested, 'tree_sha': '0' * 40}, False)
            with self.assertRaisesRegex(WorkspaceError, 'full suite'):
                stage(promotion.VERIFY, {'pr_number': number})
            record(promotion.VERIFY, tested, False)
            verified = stage(promotion.VERIFY, {'pr_number': number})
            record(promotion.VERIFY, verified, True)
            self.assertEqual(stage(promotion.LAND, {})['state'], 'authorized_publisher_required')
            self.git('switch', 'develop')
            self.git('merge', '--no-ff', '--no-edit', head)
            merged = self.git('rev-parse', 'HEAD')
            self.assertEqual(self.git('rev-parse', 'HEAD^{tree}'), tree)
            self.git('push', 'origin', 'develop')
            pr.update(state='closed', merged=True, merge_commit_sha=merged)
            self.assertEqual(stage(promotion.LAND, {})['state'], 'fixed_tag_pending')
            self.git('tag', plan['version'])
            self.git('push', 'origin', plan['version'])
            landed = stage(promotion.LAND, {})
            self.assertEqual((landed['ready'], landed['merge_sha'], landed['fixed_tag']), (True, merged, plan['version']))
            self.assertFalse(landed['channel_points_to_merge'])
            ci_tree.assert_called_with(self.work, verified, {'id': 5, 'status': 'completed', 'conclusion': 'success'})
        self.assertEqual(promotion.tag_commit(self.work, self.tag), self.heat)
        self.assertEqual(self.git('ls-remote', 'origin', 'refs/heads/' + self.source).split()[0], self.heat)

    def test_publish_approval_is_candidate_specific_and_expiring(self):
        import time
        facts = dict(repository=promotion.EVOLIS_REPO, base_branch='develop', base_sha='a'*40,
                     branch='release-promote-develop-20261129035249-abc', head_sha='b'*40, tree_sha='c'*40)
        task, binding, claim = promotion.STAGES[promotion.VERIFY], 'binding', 'claim'
        snapshot = {'definition': {'id': promotion.WORKFLOW}, 'control': {'binding': {'binding_id': binding},
                    'stop_revision': 0, 'claims': {task: {'claim_id': claim}}}, 'decisions': []}
        scope = dict(task_name=task, claim_id=claim, binding_id=binding)
        offered = promotion.approval(snapshot, 'publish', facts)
        self.assertIsNotNone(offered)
        snapshot['decisions'].append(dict(kind='task_tool_finished', tool_name=promotion.VERIFY, status='ok',
                                          call_id='exact', result=offered, **scope))
        self.assertEqual(promotion.approval_context(snapshot, task, claim, offered['clarify']['questions']), 'exact')
        snapshot['decisions'].append(dict(kind='clarify_result', development_approval='exact', stop_revision=0, **scope))
        self.assertIsNone(promotion.approval(snapshot, 'publish', facts))
        self.assertIsNotNone(promotion.approval(snapshot, 'publish', {**facts, 'head_sha': 'd'*40}))
        with patch.object(time, 'time', return_value=offered['authorization']['expires']):
            self.assertIsNotNone(promotion.approval(snapshot, 'publish', facts))

    def test_main_requires_published_develop_not_raw_heat(self):
        self.git('switch', '-c', 'main', self.base + '^')
        self.version('0.1')
        self.commit('stable')
        self.git('push', 'origin', 'main')
        with self.assertRaisesRegex(WorkspaceError, 'published develop line'):
            promotion.prepare(self.work, promotion.EVOLIS_REPO, self.source, 'main')
        with self.assertRaisesRegex(WorkspaceError, 'fixed preview tag'):
            promotion.prepare(self.work, promotion.EVOLIS_REPO, 'develop', 'main')
        self.git('tag', '0.2.11', self.base)
        self.git('push', 'origin', '0.2.11')
        with self.assertRaisesRegex(WorkspaceError, 'already be integrated'):
            promotion.prepare(self.work, promotion.EVOLIS_REPO, self.source, 'main', source_commit=self.heat)
        plan = promotion.prepare(self.work, promotion.EVOLIS_REPO, 'develop', 'main')
        self.assertEqual((plan['source_sha'], plan['source_tag'], plan['version']), (self.base, '0.2.11', '0.2'))

    def test_issue_entry_pins_completed_run_in_multi_repo_profile(self):
        from evolis.session_binding import Caller, SessionBinding, ControlDenied
        from evolis.builtin_pipeline import LAND
        from evolis.multica_intake import BIND
        repo = promotion.EVOLIS_REPO
        issue = dict(workspace_id='workspace-1', project_id=None, issue_id='issue-1', repository=repo,
                     connection='fixture', connection_fingerprint='fingerprint', identifier='TEST-9')
        run_id = '1' * 32
        source = dict(run_id=run_id, definition={'id': 'evolis-development'}, task_states={'landing': 'S'}, decisions=[
            dict(kind='task_tool_finished', tool_name=BIND, status='ok', multica_binding=issue),
            dict(kind='task_tool_finished', tool_name=LAND, call_id='land', status='ok', result={
                 'ready': True, 'merge_sha': self.heat, 'policy': {'repository': repo, 'base_branch': self.source}}),
            dict(kind='checkout', task_name='landing', to='S', action='success', metadata={'call_id': 'land'})])
        root = self.work.parent.resolve()
        service = SessionBinding(root)
        store = Mock()
        store.list_runs.return_value = [dict(source, run_id='2' * 32, task_states={'landing': 'R'}), source]
        store.read.return_value = source
        service.store = store
        self.assertEqual(promotion.from_run(store, repo, run_id), (self.source, self.heat))
        with self.assertRaisesRegex(WorkspaceError, 'another repository'):
            promotion.from_run(store, 'owner/other', run_id)
        entries = {repo.casefold(): (repo, (self.work, root / 'worktrees'), 'evolis-development'),
                   'owner/other': ('owner/other', (root / 'other', root / 'worktrees'), 'generic-pr-development')}
        args = {'workflow_name': promotion.WORKFLOW, 'issue_url': 'TEST-9'}
        caller = Caller('session', 'route')
        with self.assertRaises(ControlDenied):
            service.run(caller, args, None)
        with (patch('evolis.development_entry.repository_registry', return_value=entries),
              patch('evolis.development_entry.resolve_issue', return_value={**issue, 'repository': None,
                                                                          'title': 'Promotion fixture'}),
              patch('evolis.workspace.github_origin', return_value=(f'https://github.com/{repo}.git', repo)),
              patch('evolis.workspace.require_github_origin'), patch.object(service, '_owned', return_value=[]),
              patch('evolis.session_binding._view', return_value={})):
            from contextlib import nullcontext
            store.binding_lock.return_value = nullcontext()
            view = service.run(caller, args, None, human_issue=True)
            self.assertEqual(view['summary'], 'TEST-9: Promotion fixture')
        creation = store.create.call_args
        self.assertEqual(creation.args[0], promotion.WORKFLOW)
        self.assertEqual(creation.kwargs['execution_scope']['promotion_source_run'], run_id)
        self.assertEqual(creation.kwargs['workspace_selection'], entries[repo.casefold()][1])
        store.list_runs.return_value = [source, dict(source, run_id='3' * 32)]
        with self.assertRaisesRegex(WorkspaceError, 'No unique completed'):
            promotion.source_run_for_issue(store, issue)

    def resolved_candidate(self):
        plan = promotion.prepare(self.work, promotion.EVOLIS_REPO, self.source, 'develop')
        self.version(plan['version'])
        (self.work / 'shared.txt').write_text('both\n')
        head = self.commit('resolve')
        return dict(plan, head_sha=head, tree_sha=self.git('rev-parse', 'HEAD^{tree}'), pr_number=7)

    def test_publish_draft_pushes_exact_ref_after_scope_approval_and_reuses_pr(self):
        facts = self.resolved_candidate()
        auth = Mock()
        head = facts['head_sha']
        ref = f"refs/heads/{facts['branch']}"
        with (patch.object(promotion, 'approval', return_value={'state': 'publish_approval_required'}),
              patch.object(promotion.gh, '_gh', return_value=[])):
            self.assertEqual(promotion.publish_draft({}, self.work, facts, auth)['state'], 'publish_approval_required')
            self.assertEqual(self.git('ls-remote', 'origin', ref), '')
            auth.assert_not_called()
        with (patch.object(promotion, 'approval', return_value=None),
              patch.object(promotion.gh, '_gh', side_effect=[[], {'number': 7}, [{'number': 7}]]) as gh):
            self.assertEqual(promotion.publish_draft({}, self.work, facts, auth), 7)
            self.assertEqual(promotion.publish_draft({}, self.work, facts, auth), 7)
            self.assertEqual(gh.call_args_list[1].kwargs['body']['draft'], True)
        self.assertEqual(auth.call_args_list, [call(reserve=True, write_key='push:' + head), call(reserve=True, write_key='draft:' + head)])
        self.assertEqual(self.git('ls-remote', 'origin', ref).split()[0], head)

    def test_land_direct_waits_for_new_ci_and_merges_exact_head(self):
        facts = self.resolved_candidate()
        pr = dict(state='open', node_id='PR_Node', draft=True, mergeable=True, mergeable_state='clean')
        snapshot = {'decisions': []}
        auth = Mock()
        ready = lambda *_: pr.update(draft=False)
        with (patch('evolis.builtin_pipeline._merge_permission', return_value=True),
              patch('evolis.builtin_pipeline._release_ci', side_effect=[{'id': 9}, {'id': 9}, {'id': 10, 'conclusion': 'success'}]),
              patch('evolis.builtin_pipeline._evolis_checks', return_value=True),
              patch.object(promotion, 'approval', return_value=None),
              patch.object(promotion, 'pr_facts', return_value=pr),
              patch.object(promotion, 'check_ci_tree') as check,
              patch.object(promotion.gh, '_ready_for_review', side_effect=ready),
              patch.object(promotion.gh, '_merge_exact', return_value={'merged': True}) as merge):
            def land():
                return promotion.land_direct(None, snapshot, self.work, facts, pr, auth)
            self.assertEqual(land()['state'], 'awaiting_ready_release_ci')
            snapshot['decisions'].append(dict(kind='delivery_write_intent', tool_name=promotion.LAND, **auth.call_args.kwargs))
            self.assertEqual(land()['state'], 'github_checks_pending_or_blocked')
            merge.assert_not_called()
            self.assertIsNone(land())
            merge.assert_called_once_with(self.work, f"repos/{facts['repository']}/pulls/7", facts['head_sha'])
            check.assert_called_once_with(self.work, facts, {'id': 10, 'conclusion': 'success'})

    def test_check_ci_tree_requires_expected_step_tree_and_ordered_parents(self):
        facts = dict(repository=promotion.EVOLIS_REPO, tree_sha='c'*40, base_sha='a'*40, head_sha='b'*40)
        log = f"integration\tRecord integration input\tUTC commit={'d'*40} tree={facts['tree_sha']} parents={facts['base_sha']} {facts['head_sha']}"
        with patch.object(promotion.subprocess, 'run', return_value=Mock(stdout=log)):
            promotion.check_ci_tree(self.work, facts, {'id': 19})
        for wrong in (log.replace('Record integration input', 'Untrusted step'), log.replace('c'*40, 'e'*40),
                      log.replace('a'*40 + ' ' + 'b'*40, 'b'*40 + ' ' + 'a'*40)):
            with patch.object(promotion.subprocess, 'run', return_value=Mock(stdout=wrong)):
                with self.assertRaisesRegex(WorkspaceError, 'pinned integration tree'):
                    promotion.check_ci_tree(self.work, facts, {'id': 19})

    def test_wrong_heat_tag_refused(self):
        self.git('tag', '-f', self.tag, self.base)
        self.git('push', '--force', 'origin', self.tag)
        with self.assertRaisesRegex(WorkspaceError, 'fixed heat tag'):
            promotion.pin_heat(self.work, self.source)
