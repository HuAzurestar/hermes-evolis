import os
import subprocess
from pathlib import Path
from shutil import copyfile
from importlib.resources import files
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch, call

from evolis import release_promotion as promotion
from evolis.checkout import BUILTIN_ACCEPTANCE, Checkout
from evolis.connectors.github.release_observer import READY_TITLE
from evolis.session_binding import Caller, ControlDenied, SessionBinding
from evolis.task_tools import TASK_TOOL_REGISTRY, dispatch_task_tool, preflight_task_tool
from evolis.workflow import CapabilityRegistry
from evolis.workspace import WorkspaceError, _identity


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
        verify = promotion.STAGES[promotion.VERIFY]
        snapshot = {'task_states': {promotion.STAGES[promotion.PREPARE]: 'S'}, 'decisions': [],
                    'control': {'binding': {'binding_id': 'binding'}, 'claims': {verify: {'claim_id': verify}}}}
        def record(tool, result, success):
            task = promotion.STAGES[tool]
            call = f'call-{len(snapshot["decisions"])}'
            scope = dict(task_name=task, claim_id=task, binding_id='binding')
            snapshot['decisions'].append(dict(kind='task_tool_finished', tool_name=tool, status='ok',
                                              call_id=call, result=result, **scope))
            if success:
                snapshot['task_states'][task] = 'S'
                snapshot['decisions'].append(dict(kind='checkout', action='success', to='S',
                                                  metadata={'call_id': call}, **scope))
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
            self.assertRaisesRegex(WorkspaceError, 'full suite', stage, promotion.VERIFY, {'pr_number': number})
            tested = stage(promotion.VERIFY, {})
            self.assertEqual(tested['test_command'], list(promotion.TEST_COMMAND))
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
        snapshot['decisions'].append(dict(kind='interaction_result', development_approval='exact',
                                          approved_at=time.time(), stop_revision=0, **scope))
        self.assertIsNone(promotion.approval(snapshot, 'publish', facts))
        self.assertIsNotNone(promotion.approval(snapshot, 'publish', {**facts, 'head_sha': 'd'*40}))
        with patch.object(time, 'time', return_value=offered['authorization']['expires']):
            self.assertIsNotNone(promotion.approval(snapshot, 'publish', facts))

    def test_offline_merge_approval_window_and_execution_deadline(self):
        task = promotion.STAGES[promotion.LAND]
        scope = dict(task_name=task, claim_id='claim', binding_id='binding')
        snapshot = {'control': {'claims': {task: scope}, 'binding': scope}, 'decisions': []}
        facts = dict(repository='org/repo', base_branch='develop', base_sha='a', branch='candidate',
                     head_sha='b', tree_sha='c', pr_number=1)
        with patch.object(promotion.time, 'time', return_value=1000):
            offered = promotion.approval(snapshot, 'merge', facts)
        deadline = offered['authorization']['expires']
        self.assertEqual(deadline, 1000 + 24 * 3600)
        offer = dict(kind='task_tool_finished', status='ok', tool_name=promotion.LAND, call_id='exact',
                     result=offered, **scope)
        for source in ('hermes', 'evolis_dashboard'):
            approval = dict(kind='interaction_result', source=source, approved_at=deadline - 1,
                            development_approval='exact', **scope)
            snapshot['decisions'] = [offer, approval]
            with patch.object(promotion.time, 'time', return_value=deadline + 1798):
                self.assertIsNone(promotion.approval(snapshot, 'merge', facts))
                for key in facts:
                    self.assertIsNotNone(promotion.approval(snapshot, 'merge', {**facts, key: 'changed'}))
            with patch.object(promotion.time, 'time', return_value=deadline + 1799):
                fresh = promotion.approval(snapshot, 'merge', facts)
                self.assertGreater(fresh['authorization']['expires'], deadline)
            for stamp in (None, 'invalid', deadline, deadline + 1):
                approval['approved_at'] = stamp
                with patch.object(promotion.time, 'time', return_value=deadline + 1):
                    self.assertIsNotNone(promotion.approval(snapshot, 'merge', facts))

    def test_revised_promotion_requires_scope_for_retiring_exact_drafts(self):
        facts = dict(repository='org/repo', base_branch='develop', base_sha='a'*40, branch='candidate',
                     head_sha='b'*40, tree_sha='c'*40, pr_number=9)
        old = {'pr_number': 7, 'head_sha': 'd'*40}
        for action, tool in (('publish', promotion.VERIFY), ('merge', promotion.LAND)):
            with self.subTest(action=action), patch.object(promotion.time, 'time', return_value=1000):
                task = promotion.STAGES[tool]
                scope = dict(task_name=task, claim_id='claim', binding_id='binding')
                decisions: list[dict] = []
                snap = dict(definition={'id': promotion.WORKFLOW},
                            control={'claims': {task: scope}, 'binding': scope}, decisions=decisions)
                legacy = promotion.approval(snap, action, facts)
                old_pinned = old.copy()
                revision = dict(kind='checkout', task_name=promotion.STAGES[promotion.LAND],
                                action='revise', promotion_revision=old_pinned)
                decisions.append(revision)
                def offer(call_id, result):
                    decisions.append(dict(kind='task_tool_finished', status='ok', tool_name=tool,
                                          call_id=call_id, result=result, **scope))
                def approve(call_id):
                    decisions.append(dict(kind='interaction_result', approved_at=1000,
                                          development_approval=call_id, **scope))
                offer('legacy', legacy)
                self.assertIsNone(promotion.approval_context(snap, task, 'claim', legacy['clarify']['questions']))
                fresh = promotion.approval(snap, action, facts)
                self.assertEqual(fresh['authorization']['scope']['superseded_drafts'], [old])
                self.assertIn('#7 at ' + old['head_sha'], fresh['clarify']['questions'][0]['question'])
                approve('legacy')
                self.assertEqual(promotion.approval(snap, action, facts), fresh)
                offer('fresh', fresh)
                self.assertEqual(promotion.approval_context(snap, task, 'claim', fresh['clarify']['questions']), 'fresh')
                approve('fresh')
                self.assertIsNone(promotion.approval(snap, action, facts))
                old_pinned['head_sha'] = 'e'*40
                self.assertIsNotNone(promotion.approval(snap, action, facts))

    def test_replaced_candidate_cannot_reopen_its_old_approval_form(self):
        task = promotion.STAGES[promotion.LAND]
        row = dict(kind='task_tool_finished', tool_name=promotion.LAND, status='ok', task_name=task,
                   claim_id='c', binding_id='b')
        snapshot = {'definition': {'id': promotion.WORKFLOW}, 'control': {'binding': row, 'claims': {task: row}},
                    'decisions': []}
        facts = dict(repository='org/repo', base_branch='main', base_sha='a', branch='candidate',
                     head_sha='b', tree_sha='c', pr_number=1)
        for candidate in [facts, {**facts, 'head_sha': 'replacement'}]:
            offer = promotion.approval(snapshot, 'merge', candidate)
            snapshot['decisions'].append(dict(row, call_id=candidate['head_sha'], result=offer))
        stale_form = snapshot['decisions'][0]['result']['clarify']['questions']
        self.assertIsNone(promotion.approval_context(snapshot, task, 'c', stale_form))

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
        store.list_runs.return_value = [dict(source, run_id='2' * 32), source]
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
            view = service.run(caller, {**args, 'source_run_id': run_id}, None, human_issue=True)
            self.assertEqual(view['summary'], 'TEST-9: Promotion fixture')
        creation = store.create.call_args
        self.assertEqual(creation.args[0], promotion.WORKFLOW)
        self.assertEqual(creation.kwargs['execution_scope']['promotion_source_run'], run_id)
        self.assertEqual(creation.kwargs['workspace_selection'], entries[repo.casefold()][1])
        with self.assertRaisesRegex(WorkspaceError, 'No unique completed'):
            promotion.source_run_for_issue(store, issue)

    def resolved_candidate(self):
        plan = promotion.prepare(self.work, promotion.EVOLIS_REPO, self.source, 'develop')
        self.version(plan['version'])
        (self.work / 'shared.txt').write_text('both\n')
        head = self.commit('resolve')
        return dict(plan, head_sha=head, tree_sha=self.git('rev-parse', 'HEAD^{tree}'), pr_number=7)

    def test_revision_replaces_candidate_in_same_run_and_lands_only_new_draft(self):
        self.revision_fixture(native=False)

    def test_negative_promotion_review_revises_and_reviews_a_fresh_draft(self):
        self.revision_fixture(native=True)

    def revision_fixture(self, *, native):
        from evolis.asset_install import CAPABILITIES
        from evolis.continuation import Continuation
        from evolis.external_await import ExternalAwait
        root = self.work.parent / 'profile'
        assets = files('evolis.assets')
        for directory, names in {'workflow': [promotion.WORKFLOW], 'task': [
                'release-prepare-promote', 'release-verify-promote', 'release-review-promote', 'release-land-promote']}.items():
            (root / directory).mkdir(parents=True)
            for name in names:
                copyfile(assets / (directory + 's') / (name + '.yaml'), root / directory / (name + '.yaml'))
        # This fixture checks compatibility with already frozen three-stage Runs.
        workflow_file = root / 'workflow' / (promotion.WORKFLOW + '.yaml')
        if not native:
            workflow_file.write_text(workflow_file.read_text().replace(
                '  - id: review\n    uses: release-review-promote\n    rely: [verify-promote]\n', ''
            ).replace('    rely: [review]', '    rely: [verify-promote]'))
        worktree = dict(zip(('git_common_dir', 'git_dir'), map(str, _identity(self.work))),
                        worktree=str(self.work), repo_dir=str(self.work), base_sha=self.base)
        service, caller = SessionBinding(root), Caller('session', 'route')
        checkout = Checkout(service, BUILTIN_ACCEPTANCE)
        control = {'binding': {'session_id': 'session', 'session_key': 'route', 'binding_id': 'binding'},
                   'claims': {}, 'execution_allowed': True}
        registry = CAPABILITIES
        with patch('evolis.run_store.create_workspace', return_value=worktree):
            from uuid import uuid4
            reviewer_id, backup_id = str(uuid4()), str(uuid4())
            issue = dict(issue_id=str(uuid4()), workspace_id=str(uuid4()),
                         roles={'reviewer': {'agent_id': reviewer_id}, 'maintainer': {'agent_id': backup_id}})
            scope = {'tracker': 'multica', 'issue': issue} if native else None
            created = service.store.create(promotion.WORKFLOW, registry, control=control, execution_scope=scope)
        run_id = created['run_id']
        prepare, verify, land = (promotion.STAGES[t] for t in (promotion.PREPARE, promotion.VERIFY, promotion.LAND))
        repo = promotion.EVOLIS_REPO
        prs: dict[int, dict] = {}
        checks: dict[int, dict] = {}
        def read():
            return service.store.read(run_id)
        def submit(task, action, metadata=None):
            return checkout.submit(caller, task, action, metadata)
        def success(task, result):
            return submit(task, 'success', {'call_id': result['call_id']})
        def stage(tool, **args):
            return dispatch_task_tool(service, caller, promotion.STAGES[tool], tool, args)
        def run_review(candidate, verdict):
            from uuid import uuid4
            self.assertTrue(submit('review', 'claim')['accepted'])
            identity = {k: candidate[k] for k in ('pr_number', 'pr_url', 'head_sha', 'base_sha', 'tree_sha')}
            waiting = dict(identity, ready=False, state='review_in_progress',
                           reviewer_id=reviewer_id, workspace_id=issue['workspace_id'],
                           issue_id=issue['issue_id'], trigger_comment_id=str(uuid4()), review_run_id=str(uuid4()))
            outcome = dict(waiting, ready=verdict == 'PASS', verdict=verdict,
                           state='approved' if verdict == 'PASS' else 'fail')
            deliver = Mock(return_value=True)
            retry = verdict == 'PASS'
            failed = dict(waiting, state='review_run_not_successful', review_status='failed')
            backup = dict(waiting, reviewer_id=backup_id, trigger_comment_id=str(uuid4()), review_run_id=str(uuid4()))
            states = iter(['failed', 'completed'] if retry else ['completed'])
            external = ExternalAwait(service, deliver, lambda: True,
                                     observe=lambda _root, _snapshot, target: {**target, 'review_status': next(states)})
            def dispatch_wait(turn, args, result):
                initiated = dispatch_task_tool(service, caller, 'review', promotion.REVIEW, args,
                                               turn_id=turn, external=external)
                self.assertEqual(initiated['task_state'], 'Q', initiated)
                self.assertEqual(read()['decisions'][-1]['target']['trigger_comment_id'], result['trigger_comment_id'])
                external.sweep()
                self.assertEqual(read()['task_states']['review'], 'R')
                wake = Continuation(service, deliver).consume(caller, turn + '-wake', deliver.call_args.args[0])
                self.assertIn(promotion.REVIEW, wake['context'])
                return stage(promotion.REVIEW)
            turn = f"dispatch-{candidate['pr_number']}"
            with patch('evolis.builtin_collaboration.review', side_effect=[waiting, failed if retry else outcome]):
                result = dispatch_wait(turn, {}, waiting)
            if not retry:
                return result
            self.assertEqual(result['review_status'], 'failed')
            def backup_provider(_root, _snapshot, _cwd, facts, authorize, *, reviewer_id, **kwargs):
                self.assertTrue(kwargs['backup'])
                self.assertEqual(reviewer_id, backup['reviewer_id'])
                key = 'multica-review-backup:' + facts['head_sha']
                if not any(row.get('write_key') == key for row in _snapshot['decisions']):
                    authorize(reserve=True, write_key=key)
                    return backup
                return dict(backup, ready=True, state='approved', verdict='PASS')
            with patch('evolis.builtin_collaboration.review', side_effect=backup_provider):
                return dispatch_wait(turn + '-backup', {'retry': True}, backup)
        def pr_for(number, candidate, draft=True):
            return dict(number=number, state='open', merged=False, draft=draft, node_id=f'node{number}',
                        mergeable=True, mergeable_state='clean',
                        head=dict(ref=candidate['branch'], sha=candidate['head_sha'], repo={'full_name': repo}),
                        base=dict(ref='develop', sha=candidate['base_sha'], repo={'full_name': repo}))
        def github(_cwd, path, *, body=None):
            if body:
                self.assertTrue(body['draft'])
                self.assertEqual(body['head'], revised['branch'])
                self.assertEqual(prs[7]['state'], 'closed')
                prs[8] = pr_for(8, revised)
                return {'number': 8}
            if '?' in path:
                return [{'number': 8}] if 8 in prs else []
            return prs[int(path.rsplit('/', 1)[-1])]
        def grant(task, offer):
            snap = read()
            service.store.commit(run_id, expected_revision=snap['revision'], task_states={},
                                 decision=dict(kind='clarify_result', task_name=task, binding_id='binding',
                                               claim_id=snap['control']['claims'][task]['claim_id'],
                                               approved_at=promotion.time.time(), development_approval=offer['call_id']))
        def merge_new(_cwd, path, sha):
            self.assertEqual((path, sha), (f'repos/{repo}/pulls/8', revised['head_sha']))
            if merge.call_count == 1:
                raise promotion.gh.TransientNetworkError('Injected EOF before merge')
            self.assertEqual((prs[7]['state'], read()['decisions'][-1]['merge_retry_of']),
                             ('closed', read()['decisions'][-2]['call_id']))
            self.git('switch', 'develop')
            self.git('merge', '--no-ff', '--no-edit', sha)
            merged = self.git('rev-parse', 'HEAD')
            self.git('push', 'origin', 'develop')
            prs[8].update(state='closed', merged=True, merge_commit_sha=merged, merged_at='2026-12-02T15:50:07Z')
            return {'merged': True}
        def close_old(_cwd, path, **fields):
            self.assertEqual((path, fields), (f'repos/{repo}/pulls/7', {'state': 'closed'}))
            self.assertFalse(prs[7]['merged'])
            prs[7].update(fields)
        with (patch.object(promotion, 'github_origin', return_value=('fixture', repo)),
              patch.object(promotion.gh, '_origin'), patch.object(promotion.gh, '_gh', side_effect=github),
              patch.object(promotion, 'test_candidate') as test,
              patch('evolis.builtin_pipeline._merge_permission', return_value=True),
              patch('evolis.builtin_pipeline._release_ci', side_effect=lambda _, f, **kw: checks[f['pr_number']]),
              patch('evolis.builtin_pipeline._evolis_checks', return_value=True),
              patch.object(promotion, 'check_ci_tree') as ci_tree,
              patch.object(promotion.gh, '_ready_for_review', side_effect=lambda *_: prs[8].update(draft=False)),
              patch('evolis.builtin_pipeline._patch_pr', side_effect=close_old) as close,
              patch.object(promotion.gh, '_merge_exact', side_effect=merge_new) as merge):
            submit(prepare, 'claim')
            plan = stage(promotion.PREPARE, source_branch=self.source, target='develop')
            self.assertTrue(success(prepare, plan)['accepted'])
            self.version(plan['version'])
            (self.work / 'shared.txt').write_text('combined\n')
            old_head = self.commit('original reviewed candidate')
            submit(verify, 'claim')
            old_tests = stage(promotion.VERIFY)
            old_publish_offer = stage(promotion.VERIFY, publish=True)
            grant(verify, old_publish_offer)
            self.git('push', 'origin', plan['branch'])
            prs[7] = pr_for(7, old_tests)
            old_verify = stage(promotion.VERIFY, pr_number=7)
            self.assertTrue(success(verify, old_verify)['accepted'])
            checks[7] = {'id': 1, 'status': 'completed', 'conclusion': 'success'}
            if native:
                rejected = run_review(old_verify, 'FAIL')
                self.assertEqual(rejected['verdict'], 'FAIL')
                self.assertFalse(success('review', rejected)['accepted'])
            else:
                with self.assertRaisesRegex(ControlDenied, 'Claim land-promote'):
                    submit(land, 'revise', {'reason': 'fix review findings'})
                submit(land, 'claim')
                with self.assertRaisesRegex(ControlDenied, 'reason only'):
                    submit(land, 'revise', {'reason': ' '})
                with self.assertRaisesRegex(ControlDenied, 'reason only'):
                    submit(verify, 'revise', {'reason': 'wrong stage'})
                checks[7] = {'id': 1, 'status': 'completed', 'conclusion': 'success'}
                old_merge_offer = stage(promotion.LAND, merge=True)
                grant(land, old_merge_offer)
                snap = read()
                prs[7].update(state='closed', merged=True)
                with self.assertRaisesRegex(WorkspaceError, 'previous PR is merged'):
                    submit(land, 'revise', {'reason': 'too late'})
                self.assertEqual(read(), snap)
                prs[7].update(state='open', merged=False)
                # An exact write intent must win over a later Checkout even if no
                # GitHub response is available. Test on a read-only fork of the snapshot.
                uncertain = {**snap, 'decisions': snap['decisions'] + [
                    dict(kind='delivery_write_intent', tool_name=promotion.LAND, write_key='merge:' + old_head)]}
                with patch.object(service, 'bound_run', return_value=uncertain):
                    with self.assertRaisesRegex(WorkspaceError, 'outstanding merge'):
                        submit(land, 'revise', {'reason': 'unknown merge outcome'})
                self.assertEqual(read(), snap)
            self.git('switch', 'develop')
            self.version('0.2.12')
            (self.work / 'target-only.txt').write_text('new target content\n')
            new_base = self.commit('another preview advanced the target')
            self.git('push', 'origin', 'develop')
            prs[7] = pr_for(7, {**old_tests, 'base_sha': new_base})
            self.git('switch', plan['branch'])
            transition = submit('review' if native else land, 'revise', {'reason': 'fix review findings'})
            expected = {verify: 'P', land: 'C', **({'review': 'C'} if native else {})}
            self.assertEqual(transition['receipt']['task_states'], expected)
            self.assertEqual(read()['workspace'], worktree)
            self.assertEqual(read()['task_states'], {prepare: 'S', **expected})
            self.assertEqual(read()['control']['claims'], {})
            with self.assertRaises(ControlDenied):
                stage(promotion.LAND)
            submit(verify, 'claim')
            self.assertFalse(success(verify, old_verify)['accepted'])
            self.assertIn('revise=true', stage(promotion.VERIFY)['error'])
            new_plan = stage(promotion.VERIFY, revise=True)
            self.assertEqual(new_plan['state'], 'revision_prepared')
            self.assertEqual(new_plan['start_sha'], old_head)
            self.assertEqual(new_plan['source_sha'], self.heat)
            self.assertEqual(new_plan['source_tag'], self.tag)
            self.assertEqual((new_plan['base_sha'], new_plan['version']), (new_base, '0.2.13'))
            self.assertNotEqual(new_plan['branch'], plan['branch'])
            self.assertEqual(stage(promotion.VERIFY, revise=True)['branch'], new_plan['branch'])
            self.assertIn('clean promotion branch', stage(promotion.VERIFY)['error'])
            self.git('switch', '-c', new_plan['branch'], new_plan['start_sha'])
            self.assertIn('pinned heat and target', stage(promotion.VERIFY)['error'])
            self.git('merge', '--no-commit', '--no-ff', new_base)
            self.version(new_plan['version'])
            (self.work / 'shared.txt').write_text('corrected after review\n')
            new_head = self.commit('address review')
            self.assertIn('full suite', stage(promotion.VERIFY, publish=True)['error'])
            revised = stage(promotion.VERIFY)
            self.assertEqual(test.call_args_list, [call(self.work, old_head), call(self.work, new_head)])
            self.assertIn('revised Draft', stage(promotion.VERIFY, pr_number=7)['error'])
            offer = stage(promotion.VERIFY, publish=True)
            self.assertEqual(offer['state'], 'publish_approval_required')
            self.assertEqual(offer['authorization']['scope']['head_sha'], new_head)
            close.assert_not_called()
            self.assertEqual(self.git('ls-remote', 'origin', f"refs/heads/{revised['branch']}"), '')
            grant(verify, offer)
            new_verify = stage(promotion.VERIFY, publish=True)
            self.assertEqual((new_verify['ready'], new_verify['pr_number']), (True, 8))
            close.assert_called_once()
            self.assertTrue(success(verify, new_verify)['accepted'])
            checks[8] = checks[7].copy()
            if native:
                approved = run_review(new_verify, 'PASS')
                self.assertEqual((approved['pr_number'], approved['head_sha']), (8, new_head))
                self.assertTrue(success('review', approved)['accepted'])
            submit(land, 'claim')
            merge_offer = stage(promotion.LAND, merge=True)
            self.assertEqual(merge_offer['authorization']['scope']['pr_number'], 8)
            self.assertEqual(merge_offer['authorization']['scope']['head_sha'], new_head)
            merge.assert_not_called()
            grant(land, merge_offer)
            self.assertEqual(stage(promotion.LAND, merge=True)['state'], 'awaiting_ready_release_ci')
            self.assertEqual(stage(promotion.LAND, merge=True)['state'], 'github_checks_pending_or_blocked')
            merge.assert_not_called()
            checks[8].update(id=checks[8]['id'] + 1, run_attempt=1, display_title=READY_TITLE)
            if not native:  # Old deployments could leave a superseded Draft open.
                prs[7].update(state='open')
            self.assertEqual(stage(promotion.LAND, merge=True)['state'], 'fixed_tag_pending')
            self.assertEqual(close.call_count, 1 if native else 2)
            self.assertEqual(merge.call_count, 2)
            self.git('tag', revised['version'])
            self.git('push', 'origin', revised['version'])
            if not native:
                # Read back a legacy landing: GitHub reports the old head itself as the merge SHA.
                prs[7].update(merged=True, merge_commit_sha=old_head, merged_at='2026-12-02T15:50:10Z')
                for invalid in ({'merge_commit_sha': new_base}, {'merged_at': '2026-12-02T15:50:06Z'}):
                    with self.subTest(invalid=invalid):
                        saved = prs[7].copy()
                        prs[7].update(invalid)
                        self.assertIn('independently merged', stage(promotion.LAND)['error'])
                        prs[7] = saved
            landed = stage(promotion.LAND)
            self.assertTrue(landed['ready'], landed)
            self.assertTrue(success(land, landed)['accepted'])
            self.assertEqual(landed['pr_number'], 8)
            self.assertEqual({args[1]['head_sha'] for args, _ in ci_tree.call_args_list}, {new_head})
        self.assertEqual(set(read()['task_states'].values()), {'S'})
        self.assertEqual(self.git('ls-remote', 'origin', 'refs/heads/' + plan['branch']).split()[0], old_head)
        self.assertEqual(prs[7]['state'], 'closed')
        self.assertEqual(prs[7]['head']['sha'], old_head)
        self.assertEqual(promotion.tag_commit(self.work, self.tag), self.heat)
        self.assertEqual(self.git('ls-remote', 'origin', 'refs/heads/' + self.source).split()[0], self.heat)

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
        attempts = []
        def ready(*_):
            attempts.append(True)
            if len(attempts) == 1:
                raise promotion.gh.TransientNetworkError('fixture connection reset')
            pr.update(draft=False)
        verified_ci = dict(id=10, run_attempt=1, status='completed', conclusion='success', display_title=READY_TITLE)
        with (patch('evolis.builtin_pipeline._merge_permission', return_value=True),
              patch('evolis.builtin_pipeline._release_ci', side_effect=[{'id': 8}, {'id': 9}, {'id': 9}, verified_ci]),
              patch('evolis.builtin_pipeline._evolis_checks', return_value=True),
              patch.object(promotion, 'approval', return_value=None),
              patch.object(promotion, 'pr_facts', return_value=pr), patch.object(promotion, 'check_ci_tree') as check,
              patch.object(promotion.gh, '_ready_for_review', side_effect=ready),
              patch.object(promotion.gh, '_merge_exact', return_value={'merged': True}) as merge):
            def land():
                return promotion.land_direct(None, snapshot, self.work, facts, pr, auth)
            self.assertEqual(land()['state'], 'awaiting_ready_release_ci')
            self.assertEqual([x.kwargs['ready_after'] for x in auth.call_args_list], [8, 9])
            self.assertTrue(auth.call_args.kwargs['ready_retry'])
            snapshot['decisions'].extend(dict(kind='delivery_write_intent', tool_name=promotion.LAND, **x.kwargs)
                                         for x in auth.call_args_list)
            self.assertEqual(land()['state'], 'github_checks_pending_or_blocked')
            merge.assert_not_called()
            self.assertEqual(land(), promotion._DirectLanding(verified_ci))
            merge.assert_called_once_with(self.work, f"repos/{facts['repository']}/pulls/7", facts['head_sha'])
            check.assert_called_once_with(self.work, facts, verified_ci)

    def test_ready_only_rejects_expired_approval_and_never_merges(self):
        facts = self.resolved_candidate()
        pr = dict(state='open', draft=True, node_id='PR_Node')
        snapshot = {'decisions': []}
        auth = Mock()
        operator = {'request_id': 'operator-ready'}
        with (patch('evolis.builtin_pipeline._merge_permission', return_value=True),
              patch('evolis.builtin_pipeline._release_ci', return_value={'id': 9}),
              patch('evolis.landing.ready_wait', return_value=(None, operator)), patch('evolis.landing.time.sleep'),
              patch.object(promotion, 'approval', return_value={'state': 'merge_approval_required'}) as approval,
              patch.object(promotion, 'pr_facts', return_value=pr),
              patch.object(promotion.gh, '_ready_for_review', side_effect=lambda *_: pr.update(draft=False)) as write,
              patch.object(promotion.gh, '_merge_exact') as merge):
            with self.assertRaisesRegex(promotion.WorkspaceError, 'authorization expired or changed'):
                promotion.land_direct(None, snapshot, self.work, facts, pr, auth, ready_only=True)
            auth.assert_not_called()
            write.assert_not_called()
            approval.return_value = None
            result = promotion.land_direct(None, snapshot, self.work, facts, pr, auth, ready_only=True)
            self.assertEqual(result['state'], 'awaiting_ready_release_ci')
            self.assertIs(result['draft'], False)
            write.assert_called_once()
            self.assertEqual(auth.call_args.kwargs['ready_operator_request'], 'operator-ready')
            merge.assert_not_called()

    def test_landing_reconciles_ci_when_github_clears_pr_links(self):
        facts: dict = self.resolved_candidate()
        facts['policy'] = {key: facts[key] for key in ('repository', 'base_branch')}
        head, base, tree = (facts[key] for key in ('head_sha', 'base_sha', 'tree_sha'))
        merge_sha = 'e' * 40
        pr = dict(state='open', merged=False, draft=False, mergeable=True, mergeable_state='clean')
        linked = dict(number=facts['pr_number'], head={'sha': head}, base={'sha': base, 'ref': facts['base_branch']})
        ci = dict(id=7, head_sha=head, event='pull_request', status='completed', conclusion='success', pull_requests=[])
        newer = dict(ci, id=8)
        log = f"release-integration\tRecord integration input\tUTC commit={'d'*40} tree={tree} parents={base} {head}"
        logs = {7: log, 8: log.replace(f'parents={base}', f"parents={'f'*40}")}
        reads = []
        runs = [ci]
        def release_runs(_cwd, url):
            self.assertIn('/actions/workflows/release-ci.yml/runs?', url)
            reads.append(pr['merged'])
            return {'workflow_runs': runs}
        def read_log(args, **_):
            return Mock(stdout=logs[int(args[3])])
        def merge(*_):
            pr.update(state='closed', merged=True, merge_commit_sha=merge_sha)
            runs[:] = [ci, newer, dict(ci, id=12, event='push'), dict(ci, id=11, head_sha='0'*40),
                       dict(ci, id=10, conclusion='failure'), dict(ci, id=9, status='in_progress')]
            return {'merged': True}
        tag = Mock(return_value=None)
        authorize = Mock()
        with (patch.object(promotion, '_origin'), patch.object(promotion, 'prior', return_value=facts),
              patch.object(promotion, 'pr_facts', side_effect=lambda *_: pr.copy()),
              patch.object(promotion, 'approval', return_value=None),
              patch.object(promotion, 'validate_head', return_value=(head, tree)),
              patch('evolis.builtin_pipeline._merge_permission', return_value=True),
              patch('evolis.builtin_pipeline._evolis_checks', return_value=True),
              patch.object(promotion.gh, '_gh', side_effect=release_runs),
              patch.object(promotion.subprocess, 'run', side_effect=read_log) as log_read,
              patch.object(promotion.gh, '_merge_exact', side_effect=merge) as merge_write,
              patch.object(promotion, '_git', side_effect=['', merge_sha, f'{base} {head}', tree] * 3),
              patch.object(promotion, 'ancestor', return_value=True),
              patch.object(promotion, 'check_source'), patch.object(promotion, 'tag_commit', tag)):
            def land(**args):
                return promotion.execute(None, {'decisions': []}, self.work, promotion.LAND, args, authorize)

            # Unmerged PRs must not read logs for unlinked runs.
            self.assertEqual(land()['state'], 'release_ci_pending_or_failed')
            log_read.assert_not_called()
            runs[:] = [dict(ci, pull_requests=[linked])]
            reads.clear()
            self.assertEqual(land(merge=True)['state'], 'fixed_tag_pending')
            self.assertEqual(reads, [False])
            self.assertEqual([c.args[0][3] for c in log_read.call_args_list], ['7'])
            merge_write.assert_called_once()

            # A fresh readback (including manual merges) must reject unrelated runs
            # and try the older successful run when the newest log has a wrong base.
            log_read.reset_mock()
            tag.side_effect = lambda _, name: merge_sha if name == facts['version'] else None
            self.assertEqual(land()['state'], 'landing_verified')
            self.assertEqual([c.args[0][3] for c in log_read.call_args_list], ['8', '7'])
            logs[7] = log.replace(f'tree={tree}', f"tree={'0'*40}")
            self.assertEqual(land()['state'], 'release_ci_pending_or_failed')
            merge_write.assert_called_once()

    def test_check_ci_tree_requires_expected_step_tree_and_ordered_parents(self):
        facts = dict(repository=promotion.EVOLIS_REPO, tree_sha='c'*40, base_sha='a'*40, head_sha='b'*40)
        log = f"release-integration\tRecord integration input\tcommit={'d'*40} tree={'c'*40} parents={'a'*40} {'b'*40}"
        with patch.object(promotion.subprocess, 'run', return_value=Mock(stdout=log)):
            promotion.check_ci_tree(self.work, facts, {'id': 19})
        for wrong in (log.replace('Record integration input', 'Untrusted step'), log.replace('c'*40, 'e'*40),
                      log.replace('a'*40 + ' ' + 'b'*40, 'b'*40 + ' ' + 'a'*40)):
            with patch.object(promotion.subprocess, 'run', return_value=Mock(stdout=wrong)):
                with self.assertRaisesRegex(WorkspaceError, 'pinned integration tree'):
                    promotion.check_ci_tree(self.work, facts, {'id': 19})

    def test_unknown_step_requires_exact_job_and_unbroken_log(self):
        facts = dict(repository=promotion.EVOLIS_REPO, tree_sha='c'*40, base_sha='a'*40, head_sha='b'*40)
        stamp, run = '2026-12-14T14:54:16', dict(id=19, run_attempt=1)
        done = dict(status='completed', conclusion='success')
        step = dict(name='Record integration input', number=5, started_at=stamp+'Z', completed_at=stamp+'Z', **done)
        job = dict(name='release-integration', id=77, run_id=19, run_attempt=1, head_sha='b'*40, steps=[step], **done)
        command = "git show -s --format='commit=%H tree=%T parents=%P' HEAD"
        record = f"commit={'d'*40} tree={'c'*40} parents={'a'*40} {'b'*40}"
        rows = [stamp+'.3321047Z '+s for s in ('##[group]Run '+command, command, '##[endgroup]', record,
                                              "##[group]Run python -m pip install 'tomli>=2,<3'")]
        log = '\n'.join('release-integration\tUNKNOWN STEP\t'+s for s in rows)
        with (patch.object(promotion.subprocess, 'run') as cli, patch.object(promotion.gh, '_gh') as api):
            def verify(text=log, candidate=job, target=run):
                cli.side_effect = [Mock(stdout=text), Mock(stdout='\n'.join(rows))]
                api.return_value = dict(total_count=1, jobs=[candidate])
                promotion.check_ci_tree(self.work, facts, target)
            verify()
            self.assertEqual(cli.call_args_list[0].args[0][-2:], ['--attempt', '1'])
            api.assert_called_once_with(self.work, f"repos/{facts['repository']}/actions/runs/19/attempts/1/jobs")
            self.assertEqual(cli.call_args.args[0][-1], f"repos/{facts['repository']}/actions/jobs/77/logs")
            for bad in (log.replace('d'*40, 'e'*40), log.replace(command, 'echo'), log+'\n'+log,
                        log.replace(record, '##[endgroup]\n'+record), log.replace('14:54:16', '14:54:18')):
                self.assertRaises(promotion.CIIntegrationMismatch, verify, bad)
            for delta in (dict(id=None), dict(name='other'), dict(run_id=20), dict(run_attempt=True),
                        dict(run_attempt=2), dict(head_sha='a'*40), dict(status='queued'), dict(conclusion='failed'),
                        dict(steps=[step, step]), dict(steps=[dict(step, started_at='0Z')]),
                        dict(steps=[dict(step, status='in_progress')]), dict(steps=[dict(step, conclusion='failure')])):
                self.assertRaises(promotion.CIIntegrationMismatch, verify, log, dict(job, **delta))
            self.assertRaises(promotion.CIIntegrationMismatch, verify, log, job, {'id': 19})
            api.side_effect = promotion.gh.TransientNetworkError('offline')
            self.assertRaises(promotion.gh.TransientNetworkError, verify)

    def test_check_ci_tree_honors_frozen_credentials(self):
        facts = dict(repository=promotion.EVOLIS_REPO, tree_sha='c'*40, base_sha='a'*40, head_sha='b'*40)
        log = f"release-integration\tRecord integration input\tcommit={'d'*40} tree={'c'*40} parents={'a'*40} {'b'*40}"
        ref = 'EVOLIS_GITHUB_TOKEN_FIXTURE'
        scope = {'execution_scope': {'project_context': {'github_token_ref': ref}}}
        with (patch.dict(os.environ, {'GH_TOKEN': 'ambient', ref: 'scoped',
                                     'EVOLIS_GITHUB_TOKEN_OTHER': 'other'}, clear=True),
              promotion.gh.project_github_scope(scope),
              patch.object(promotion.subprocess, 'run', return_value=Mock(stdout=log)) as run):
            promotion.check_ci_tree(self.work, facts, {'id': 19})
            env = run.call_args.kwargs['env']
            self.assertEqual(env['GH_TOKEN'], 'scoped')
            self.assertFalse(any(k.startswith('EVOLIS_GITHUB_TOKEN_') for k in env))
            del os.environ[ref]
            run.reset_mock()
            with self.assertRaisesRegex(WorkspaceError, 'credential reference is unavailable'):
                promotion.check_ci_tree(self.work, facts, {'id': 19})
            run.assert_not_called()

    def test_wrong_heat_tag_refused(self):
        self.git('tag', '-f', self.tag, self.base)
        self.git('push', '--force', 'origin', self.tag)
        with self.assertRaisesRegex(WorkspaceError, 'fixed heat tag'):
            promotion.pin_heat(self.work, self.source)
