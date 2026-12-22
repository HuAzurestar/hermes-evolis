from concurrent.futures import ThreadPoolExecutor
from legacy_block_fixture import legacy_block
import json
import os
import re
from threading import Event
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlencode

from evolis import builtin_pipeline as pipeline, development_entry as entry
from evolis.asset_install import AssetManager, CAPABILITIES
from legacy_block_fixture import HistoricalClarify
from evolis.clarify import question_contract
from evolis.continuation import Continuation, _candidate
from evolis.dashboard_clarify import pending_clarify, StaleClarify
from evolis.dashboard_interaction import submit_interaction
from evolis.dashboard_ready import ready_form
from evolis.interaction import resolve_interaction, StaleInteraction
from evolis.multica_intake import BIND, DETAILS
from evolis.session_binding import ControlDenied
from evolis.task_tools import dispatch_task_tool
from evolis.workspace import WorkspaceError
import test_builtin_development as fixtures
import test_dashboard_cancel as operator
from test_pola206_ci import check_blocked_approval
from test_prepare_merge_method import mock_prepare_reads, repo_settings

git = fixtures.git


class PipelineTests(fixtures.BundledDevelopmentTests):
    # Reuse the real-Git fixture without the legacy cases/test suite.
    test_evolis_run_targeted_evidence_and_role_policy = None
    test_generic_run_exact_review_then_real_git_landing = None
    test_role_mapping_is_reusable_without_git_and_never_switches_workspace = None
    test_shared_verification_survives_removing_one_asset = None

    def setUp(self):
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('MULTICA_CLI_PATH', None)
        super().setUp()
        self.manager = AssetManager(self.profile, package_version='current')
        self.manager.mutate('add', entry.GENERIC)
        self.manager.mutate('add', entry.EVOLIS)

    def test_raw_link_enters_both_scoped_workflows_and_cannot_switch_issue(self):
        workspace = '00000000-0000-4000-8000-000000000001'
        issue = '00000000-0000-4000-8000-000000000002'
        other = '00000000-0000-4000-8000-000000000003'
        base_url = 'https://multica.example.test/multica'
        link = base_url + '/somewhere/issues/TEST-4'
        self.assertEqual(entry.issue_entities('完成 ' + link + '。')[0], (link,))
        self.assertEqual(entry.issue_entities(link)[0], (link,))
        self.assertEqual(entry.issue_entities('`' + link + '`')[0], ())
        for repo, workflow in (('Org/repo', entry.GENERIC), (entry.EVOLIS_REPO, entry.EVOLIS)):
            git(self.repo, 'remote', 'set-url', 'origin', f'https://github.com/{repo}.git')
            (self.profile / 'evolis' / 'multica.json').write_text(json.dumps({'server_url': base_url,
                    'scopes': [{'workspace_id': workspace, 'project_id': None, 'workspace_slug': 'somewhere',
                                'repository': repo}]}))
            row = {'id': issue, 'workspace_id': workspace, 'project_id': None, 'identifier': 'TEST-4', 'status': 'todo',
                   'title': 'Fixture demand'}
            from types import SimpleNamespace
            fixture = SimpleNamespace(stdout=json.dumps(row).encode())
            # Patch only native provider reads, never Git or the Run store.
            import subprocess
            run = subprocess.run
            def execute(argv, *args, **kwargs):
                return fixture if argv[0] == 'multica' else run(argv, *args, **kwargs)
            with patch('evolis.gateway.multica.subprocess.run', side_effect=execute):
                with self.assertRaises(WorkspaceError):
                    self.binding.run(self.caller, {'issue_url': link.replace('multica.example.test', 'other.test')}, CAPABILITIES)
                result = self.binding.run(self.caller, {'issue_url': link}, CAPABILITIES)
                self.assertEqual(result['workflow_name'], workflow)
                self.assertEqual(result['task_name'], 'intake')
                self.assertEqual(result['intake_target']['issue_id'], issue)
                self.submit('intake', 'claim')
                self.submit('intake', 'success', {'work_content': 'skip'}, accepted=False)
                self.assertIn('original routed', self.call('intake', BIND, issue_id=other)['error'])
                self.assertEqual(self.call('intake', BIND, workspace_id=workspace, issue_id=issue)['issue_id'], issue)
                details = self.call('intake', DETAILS)
                self.assertEqual(details['issue_content']['title'], 'Fixture demand')
                self.submit('intake', 'success', {'work_content': 'Fixture demand', 'call_id': details['call_id']})
                self.assertEqual(self.binding.store.read(result['run_id'])['task_states']['prepare'], 'P')
                self.binding.logout(self.caller)

    def ask(self, facts, choice, call_id, *, alter=False):
        q = facts['clarify']['questions'][0].copy()
        if alter:
            q['question'] += ' altered'
        spec = question_contract([{'qid': '1', 'question': q['question'], 'choices_offered': q['choices'],
                                   'multi_select': False}])
        clarify = HistoricalClarify(self.binding)
        turn = 'turn-' + call_id
        clarify.register(self.caller, turn, call_id, 'form-id', clarify.capture(self.caller, turn), spec, [q])
        clarify.resolved(self.caller, turn, call_id, 'form-id', 'submitted')
        clarify.result(self.caller, turn, call_id, json.dumps({'outcome': 'submitted', 'responses': [{
            'status': 'answered', 'question': q['question'], 'choices_offered': q['choices'], 'user_response': choice,
        }]}), spec)

    def test_parallel_runs_preserve_each_heat_test_target(self):
        from evolis.session_binding import Caller

        git(self.repo, 'remote', 'set-url', 'origin', f'https://github.com/{entry.EVOLIS_REPO}.git')
        release_a = 'release-20261128010000-abc'
        release_b = 'release-20261128020000-def'
        policy_file = self.profile / 'evolis' / f'{entry.EVOLIS}.json'
        policy_file.write_text(json.dumps({'repository': entry.EVOLIS_REPO, 'release_branch': release_a}))
        first = self.binding.run(self.caller, {'workflow_name': entry.EVOLIS, 'release_branch': release_a}, CAPABILITIES)
        other = Caller('other-session', 'other-route')
        second = self.binding.run(other, {'workflow_name': entry.EVOLIS, 'release_branch': release_b}, CAPABILITIES)
        policy_file.write_text('not JSON: do not read it again')
        for caller, result, release in ((self.caller, first, release_a), (other, second, release_b)):
            self.caller = caller
            snapshot = self.binding.store.read(result['run_id'])
            self.assertEqual(snapshot['execution_scope']['release_branch'], release)
            cwd = self.root / 'trees' / result['run_id']
            self.submit('intake', 'claim')
            self.submit('intake', 'success', {'work_content': 'Work without Multica'})
            self.submit('prepare', 'claim')
            git(cwd, 'switch', '-qc', f'work-{result["run_id"]}')
            with mock_prepare_reads(entry.EVOLIS_REPO, self.base):
                args = {'branch': f'work-{result["run_id"]}'}
                wrong = release_b if release == release_a else release_a
                self.assertIn('frozen release target', self.call('prepare', pipeline.PREPARE, **args,
                                                                     release_branch=wrong)['error'])
                prepared = self.call('prepare', pipeline.PREPARE, **args)
                self.assertEqual(prepared['policy']['base_branch'], release)
                self.submit('prepare', 'success', {'call_id': prepared['call_id']})
            readback = self.binding.store.read(result['run_id'])
            self.assertEqual(pipeline._spec(self.profile, readback, cwd, preparing=False)['base_branch'], release)
        self.assertNotEqual(first['workspace']['worktree'], second['workspace']['worktree'])

    def test_prepare_before_work_commit_and_bind_release_once_in_review(self):
        git(self.repo, 'remote', 'set-url', 'origin', f'https://github.com/{entry.EVOLIS_REPO}.git')
        result = self.binding.run(self.caller, {'workflow_name': entry.EVOLIS}, CAPABILITIES)
        self.run_id = result['run_id']
        self.cwd = self.root / 'trees' / self.run_id
        branch = f'work-{self.run_id}'
        git(self.cwd, 'switch', '-qc', branch)
        self.submit('intake', 'claim')
        self.submit('intake', 'success', {'work_content': 'Change test text'})
        self.submit('prepare', 'claim')
        with mock_prepare_reads(entry.EVOLIS_REPO, self.base):
            prepared = self.call('prepare', pipeline.PREPARE, branch=branch)
            self.assertTrue(prepared.get('ready'), prepared)
            self.assertIsNone(prepared['policy']['base_branch'])
            self.submit('prepare', 'success', {'call_id': prepared['call_id']})
        sent = []

        def deliver(message, **_):
            sent.append(message)
            return True

        continuation = Continuation(self.binding, deliver)
        continuation.finish(self.caller, 'before-develop', user_message='Start development')
        stale_offer, = sent
        self.submit('develop', 'claim')
        (self.cwd / 'change.txt').write_text('new candidate\n')
        git(self.cwd, 'commit', '-qam', 'work anchor')
        head = git(self.cwd, 'rev-parse', 'HEAD')
        target = f'release-20261128020000-{head[:3]}'
        alternate = f'release-20261128030000-{head[:3]}'
        self.submit('develop', 'success', {'head_sha': head}, self.report('verification_report', {
            'head_sha': head, 'command': 'git diff --check', 'exit_code': 0}))
        self.submit('review', 'claim')
        # A legacy singleton belonging to another Run must not pin this Run.
        (self.profile / 'evolis' / f'{entry.EVOLIS}.json').write_text(json.dumps({
            'repository': entry.EVOLIS_REPO, 'release_branch': 'release-20261128010000-bad'}))
        self.assertIn('before opening a PR', self.call('review', pipeline.REVIEW, pr_number=4)['error'])
        with patch.object(pipeline.gh, '_remote', return_value=head):
            self.assertIn('verified develop baseline', self.call('review', pipeline.REVIEW,
                                                                release_branch=target)['error'])
        wrong_anchor = '000' if head[:3] != '000' else '001'
        with patch.object(pipeline.gh, '_remote', return_value=self.base):
            self.assertIn('must match a work commit', self.call('review', pipeline.REVIEW,
                release_branch=f'release-20261128020000-{wrong_anchor}')['error'])
        started, release = Event(), Event()

        def remote(_cwd, ref):
            if ref == 'refs/heads/' + alternate:
                started.set()
                if not release.wait(5):
                    raise AssertionError('race fixture did not release remote read')
            return self.base

        with patch.object(pipeline.gh, '_remote', side_effect=remote), ThreadPoolExecutor(max_workers=1) as worker:
            racing = worker.submit(self.call, 'review', pipeline.REVIEW, release_branch=alternate)
            try:
                self.assertTrue(started.wait(5))
                bound = self.call('review', pipeline.REVIEW, release_branch=target)
            finally:
                release.set()
            self.assertEqual(bound['state'], 'release_target_bound')
            self.assertIn('bound to a different release target', racing.result(timeout=5)['error'])
            self.assertIn('frozen release target', self.call('review', pipeline.REVIEW,
                                                            release_branch=alternate)['error'])
            self.assertEqual(self.call('review', pipeline.REVIEW, release_branch=target)['state'],
                             'release_target_bound')
        self.submit('review', 'success', {'call_id': bound['call_id']}, accepted=False)
        self.submit('review', 'revise', {'reason': 'Small adjustment'})
        self.assertEqual(continuation.consume(self.caller, 'stale', stale_offer)['action'], 'block')
        continuation.finish(self.caller, 'after-revise', user_message='Address review')
        self.assertEqual(len(sent), 2)
        self.assertNotEqual(sent[-1], stale_offer)
        self.assertIn('Claim the current Task "develop"', continuation.consume(
            self.caller, 'revised-claim', sent[-1])['context'])
        final = self.binding.store.read(self.run_id)
        self.assertEqual(pipeline.release_target(final), target)
        self.assertEqual([row['release_target'] for row in final['decisions'] if 'release_target' in row], [target])
        self.assertEqual(self.binding.list(self.caller, 'workflow_run')['runs'][0]['execution_scope']['release_branch'], target)

    def test_evolis_draft_revision_rebaseline_and_exact_landing_on_one_legacy_run(self):
        self._evolis_draft_revision(pipeline.APPROVE)

    def test_evolis_dashboard_decline_does_not_rearm_handoff_or_clear_acceptance(self):
        self._evolis_draft_revision(pipeline.DECLINE)

    def _evolis_draft_revision(self, choice):
        repo = entry.EVOLIS_REPO
        version_file = self.repo / 'pyproject.toml'

        def version(cwd, value):
            (cwd / version_file.name).write_text(f'[project]\nversion = "{value}"\n', encoding='utf-8')
            git(cwd, 'add', version_file.name)
            git(cwd, 'commit', '-qm', 'Fixture package version')

        version(self.repo, '0.2.7')
        old_base = git(self.repo, 'rev-parse', 'HEAD')
        git(self.repo, 'push', '-q', 'origin', 'HEAD:develop')
        git(self.repo, 'remote', 'set-url', 'origin', f'https://github.com/{repo}.git')
        create = self.binding.store.create

        def create_legacy(*args, **kwargs):
            return create(*args, **{**kwargs, 'execution_scope': None})

        with patch.object(self.binding.store, 'create', side_effect=create_legacy):
            self.run_id = self.binding.run(self.caller, {'workflow_name': entry.EVOLIS}, CAPABILITIES)['run_id']
        self.assertFalse(self.binding.store.read(self.run_id).get('execution_scope'))
        self.cwd = self.root / 'trees' / self.run_id
        branch = 'work-fixture'
        git(self.cwd, 'switch', '-qc', branch)
        git(self.cwd, 'remote', 'set-url', 'origin', str(self.remote))
        original_git = pipeline._git
        prs, operations = {}, []
        ci_pass = False
        draft_ci = 'success'
        ci_exact = True

        def local_git(cwd, *args):
            if args[:3] == ('remote', 'add', 'origin'):
                args = (*args[:3], str(self.remote))
            return original_git(cwd, *args)

        def get(number):
            row = prs[number]
            if row['state'] == 'open':
                row['head']['sha'] = git(self.remote, 'rev-parse', branch)
            return row

        def github(_cwd, path, *, body=None):
            path, _, query = path.partition('?')
            if body:
                self.assertTrue(body['draft'])
                self.assertEqual(body['head'], branch)
                number = len(prs) + 1
                prs[number] = {'number': number, 'state': 'open', 'merged': False, 'draft': True,
                               'node_id': f'fixture{number}', 'body': body['body'], 'mergeable': True,
                               'mergeable_state': 'clean',
                               'head': {'ref': branch, 'repo': {'full_name': repo}},
                               'base': {'ref': body['base'], 'sha': git(self.remote, 'rev-parse', body['base']),
                                        'repo': {'full_name': repo}}}
                operations.append(('draft', number))
                return get(number)
            if '/actions/' in path:
                row = get(2)
                return {'workflow_runs': [] if draft_ci is None else [{'event': 'pull_request',
                    'head_sha': row['head']['sha'], 'status': 'queued' if draft_ci == 'queued' else 'completed',
                    'pull_requests': [row if ci_exact else {**row, 'number': 1}], 'id': 200 if ci_pass else 100,
                    'conclusion': draft_ci}]}
            if path == 'user':
                return {'login': repo.split('/')[0]}
            if query:
                return [get(n) for n, row in prs.items() if row['base']['ref'] == parse_qs(query)['base'][0]]
            return repo_settings(repo) if path == f'repos/{repo}' else get(int(path.rsplit('/', 1)[1]))

        def close(_cwd, path, **data):
            self.assertEqual(data, {'state': 'closed'})
            number = int(path.rsplit('/', 1)[1]); get(number).update(state='closed')
            operations.append(('close', number))

        ready_attempts = []

        def ready(_cwd, node):
            self.assertEqual(node, 'fixture2')
            ready_attempts.append(node)
            if len(ready_attempts) <= 3:
                raise pipeline.gh.TransientNetworkError('fixture temporary EOF')
            get(2)['draft'] = False
            operations.append(('ready', 2))

        def merge(argv, _label, _cwd, data):
            self.assertEqual(argv[-3], f'repos/{repo}/pulls/2/merge')
            pr = get(2)
            head, base = pr['head']['sha'], pr['base']['sha']
            self.assertEqual(json.loads(data), {'sha': head, 'merge_method': 'squash'})
            self.assertTrue(ci_pass)
            self.assertFalse(pr['draft'])
            landed = git(self.cwd, 'commit-tree', head + '^{tree}', '-p', base, '-m', 'fixture squash')
            git(self.cwd, 'push', '-q', 'origin', f"{landed}:refs/heads/{pr['base']['ref']}")
            pr.update(state='closed', merged=True, merge_commit_sha=landed)
            operations.append(('merge', 2))
            return {'merged': True}

        def checkout_test():
            head = git(self.cwd, 'rev-parse', 'HEAD')
            git(self.cwd, 'diff', '--check', old_base, head)
            self.submit('develop', 'success', {'head_sha': head}, self.report('verification_report', {
                'head_sha': head, 'exit_code': 0, 'command': 'git diff --check'}))
            self.submit('review', 'claim')
            return head

        with (patch.object(pipeline, 'configured_origin', return_value=(self.repo, repo)),
              patch.object(pipeline.gh, '_origin'), patch.object(pipeline, '_git', side_effect=local_git),
              patch.object(pipeline.gh, '_gh', side_effect=github),
              patch.object(pipeline, '_patch_pr', side_effect=close, create=True),
              patch.object(pipeline.gh, '_ready_for_review', side_effect=ready),
              patch.object(pipeline.gh, '_cli', side_effect=merge),
              patch.object(pipeline, '_child_review', side_effect=lambda _s, facts, _op: {**facts, 'ready': True})):
            self.submit('intake', 'claim')
            self.submit('intake', 'success', {'work_content': 'Change fixture bytes'})
            self.submit('prepare', 'claim')
            prepared = self.call('prepare', pipeline.PREPARE, branch=branch)
            self.assertTrue(prepared.get('ready'), prepared)
            self.submit('prepare', 'success', {'call_id': prepared['call_id']})
            self.submit('develop', 'claim')
            (self.cwd / 'change.txt').write_text('first\n', encoding='utf-8')
            git(self.cwd, 'commit', '-qam', 'First work anchor')
            stamp = '20261128010000'
            anchor = git(self.cwd, 'rev-parse', 'HEAD')[:3]
            version(self.cwd, f'0.2.7.post{stamp}+g{anchor}')
            checkout_test()
            first = self.call('review', pipeline.REVIEW, publish=True)
            self.assertEqual(first.get('state'), 'draft_published', first)
            self.assertEqual(first['pr_number'], 1)
            self.assertEqual(self.call('review', pipeline.REVIEW, publish=True).get('pr_number'), 1)
            self.submit('review', 'success', {'call_id': first['call_id']}, accepted=False)
            self.submit('review', 'revise', {'reason': 'Changes requested'})
            self.submit('develop', 'claim')
            (self.cwd / 'change.txt').write_text('revised\n', encoding='utf-8')
            git(self.cwd, 'commit', '-qam', 'Address review')
            second_head = checkout_test()
            amended = self.call('review', pipeline.REVIEW, publish=True)
            self.assertEqual((amended.get('pr_number'), amended.get('head_sha')), (1, second_head), amended)
            self.submit('review', 'revise', {'reason': 'Use the new develop baseline'})
            self.submit('develop', 'claim')
            version(self.repo, '0.2.8')
            new_base = git(self.repo, 'rev-parse', 'HEAD')
            git(self.repo, 'push', '-q', str(self.remote), 'HEAD:develop')
            git(self.cwd, 'fetch', '-q', 'origin', 'develop')
            git(self.cwd, 'merge', '--no-commit', '--no-ff', '-X', 'ours', 'FETCH_HEAD')
            git(self.cwd, 'commit', '-qm', 'Integrate live develop')
            anchor = git(self.cwd, 'rev-parse', 'HEAD')[:3]
            version(self.cwd, f'0.2.8.post20261128020000+g{anchor}')
            final_head = checkout_test()
            self.assertIn('explicit base_sha', self.call('review', pipeline.REVIEW, publish=True)['error'])
            new = self.call('review', pipeline.REVIEW, publish=True, base_sha=new_base)
            self.assertEqual(new.get('pr_number'), 2, new)
            self.assertEqual(new['supersedes']['pr_number'], 1)
            self.assertEqual(git(self.remote, 'rev-parse', first['policy']['base_branch']), old_base)
            self.assertEqual(get(1)['state'], 'closed')
            self.assertIn('existing PR', self.call('review', pipeline.REVIEW, pr_number=1)['error'])
            review = self.call('review', pipeline.REVIEW, pr_number=2, operation_id='fixture')

            def request(**args):
                return dispatch_task_tool(self.binding, self.caller, 'acceptance', pipeline.ACCEPT, args,
                                          turn_id='fixture-handoff-turn')

            with self.assertRaises(ControlDenied):
                request(request_approval=True)
            self.submit('review', 'success', {'call_id': review['call_id']})
            self.submit('acceptance', 'claim')
            store = self.binding.store
            if choice == pipeline.APPROVE:
                self.assertIn('clarify', request())
                self.assertIsNone(pending_clarify(store.read(self.run_id)))
                self.assertIn('error', request(request_approval=1))
                with self.assertRaisesRegex(ControlDenied, 'host Turn'):
                    self.call('acceptance', pipeline.ACCEPT, request_approval=True)
                for draft_ci, ci_exact in [(None, True), ('queued', True), ('failure', True), ('success', False)]:
                    check_blocked_approval(self, request(request_approval=True), draft_ci, operations)
                draft_ci, ci_exact = 'success', True

                # Fail the atomic publication after admission: neither the receipt nor wait can leak.
                from evolis.run_store import _publish

                def fail_publication(path, snapshot):
                    if snapshot['decisions'][-1]['kind'] == 'interaction_wait':
                        raise OSError('fixture publication failure')
                    return _publish(path, snapshot)

                before = store.read(self.run_id)
                with patch('evolis.run_store._publish', side_effect=fail_publication):
                    with self.assertRaisesRegex(WorkspaceError, 'outcome could not be recorded'):
                        request(request_approval=True)
                after = store.read(self.run_id)
                self.assertEqual(after['task_states']['acceptance'], 'R')
                self.assertEqual([r['kind'] for r in after['decisions'][before['revision']:]], ['task_tool_started'])

                commit = store.commit

                def race_publication(run_id, **kwargs):
                    if kwargs['task_states'] == {'acceptance': 'B'}:
                        commit(run_id, expected_revision=kwargs['expected_revision'], task_states={},
                               decision={'kind': 'fixture_concurrent_change'})
                    return commit(run_id, **kwargs)

                with patch.object(store, 'commit', side_effect=race_publication):
                    self.assertIn('changed during approval preflight', request(request_approval=True)['error'])
                after_race = store.read(self.run_id)
                self.assertEqual(after_race['task_states']['acceptance'], 'R')
                self.assertIsNone(pending_clarify(after_race))
                self.assertEqual(after_race['decisions'][-1]['status'], 'error')

            before = store.read(self.run_id)
            handoff = request(request_approval=True)
            self.assertEqual(handoff.get('outcome'), 'deferred_to_dashboard', handoff)
            self.assertNotIn('clarify', handoff)
            waiting = store.read(self.run_id)
            self.assertEqual(waiting['task_states']['acceptance'], 'B')
            self.assertEqual([r['kind'] for r in waiting['decisions'][before['revision']:]],
                             ['task_tool_started', 'task_tool_finished', 'interaction_wait'])
            pending = pending_clarify(waiting)
            assert pending is not None
            wait, candidate = pending
            assert candidate is not None
            self.assertEqual(wait['interaction_id'], handoff['interaction_id'])
            self.assertEqual(wait['development_approval_call'], handoff['call_id'])
            self.assertEqual((candidate['head_sha'], candidate['base_sha'], candidate['policy']['base_branch']),
                             (final_head, new_base, new['policy']['base_branch']))
            self.assertFalse(wait['interaction_spec']['questions'][0]['allow_other'])
            with self.assertRaises(ControlDenied):
                request(request_approval=True)
            with self.assertRaisesRegex(StaleInteraction, 'only be submitted on Dashboard'):
                resolve_interaction(store, self.run_id, expected_revision=waiting['revision'], claim_id=wait['claim_id'],
                                    interaction_id=wait['interaction_id'], source='hermes', answers=[choice])
            form = {key: [wait[key]] for key in ('claim_id', 'interaction_id')}
            form.update(run_id=[self.run_id], revision=[str(waiting['revision'])], answer_0=[choice])
            answered = submit_interaction(store, self.run_id, form)
            with self.assertRaises(StaleClarify):
                submit_interaction(store, self.run_id, form)
            answer = 'approved' if choice == pipeline.APPROVE else 'declined'
            for args in ({}, {'request_approval': True}):
                reply = request(**args)
                self.assertEqual((reply['outcome'], reply['approval_decision'], reply['call_id']),
                                 ('approval_already_answered', answer, handoff['call_id']))
            self.assertEqual(store.read(self.run_id), answered)
            plan = self.report('validation_plan', {'head_sha': final_head, 'pr_url': new['pr_url'], 'features': 'fixture',
                              'test_method': 'inspect tree', 'test_environment': 'isolated fixture'})
            target_path = self.profile / 'evolis' / 'evidence' / self.run_id / 'target.json'
            target_path.write_text(json.dumps({'head_sha': final_head, 'environment': {
                'host': 'fixture', 'profile': 'fixture', 'platform': 'macos', 'port': 18065,
                'isolated_profile': True, 'independent_port': True, 'reachability_evidence': 'synthetic fixture'},
                'cases': [{'kind': 'workflow', 'scenario': 'test acceptance gate', 'verdict': 'pass',
                           'evidence': 'synthetic fixture input'}]}), encoding='utf-8')
            evidence = {**plan, 'targeted_test': {'kind': 'file', 'ref': target_path.name}}
            self.submit('acceptance', 'success', {'call_id': handoff['call_id']}, plan, accepted=False)
            wrong_plan = self.report('validation_plan', {'head_sha': second_head, 'pr_url': new['pr_url'],
                                     'features': 'fixture', 'test_method': 'inspect tree',
                                     'test_environment': 'isolated fixture'}, ref='stale-plan.json')
            self.submit('acceptance', 'success', {'call_id': handoff['call_id']},
                        {**evidence, **wrong_plan}, accepted=False)
            self.submit('acceptance', 'success', {'call_id': handoff['call_id']}, evidence,
                        accepted=choice == pipeline.APPROVE)
            if choice == pipeline.DECLINE:
                with self.assertRaises(ControlDenied):
                    self.call('landing', pipeline.LAND, merge=True)
                self.assertEqual(operations, [('draft', 1), ('draft', 2), ('close', 1)])
                return
            self.submit('landing', 'claim')
            # A pending merge must not be bypassed by the shared Checkout revise action.
            before = self.binding.store.read(self.run_id)
            with patch.object(pipeline, '_reserved', return_value=True) as reserved:
                with self.assertRaisesRegex(ControlDenied, 'Read back the outstanding merge'):
                    self.submit('landing', 'revise', {'reason': 'Rebaseline before landing'})
                reserved.assert_called_once_with(before, pipeline.LAND, 'merge:' + final_head)
            self.assertEqual(self.binding.store.read(self.run_id), before)
            self.assertIn('not permitted', self.call('landing', pipeline.LAND, merge=True)['error'])
            (self.profile / 'evolis' / f'{entry.EVOLIS}.json').write_text(json.dumps({
                'repository': repo, 'allow_merge': True}), encoding='utf-8')
            self.assertTrue(pipeline._merge_permission(self.profile, entry.EVOLIS, repo))
            registry = self.profile / 'evolis' / 'repositories.json'
            registry.write_text('{"repositories": []}', encoding='utf-8')
            self.assertIn('not permitted', self.call('landing', pipeline.LAND, merge=True)['error'])
            registry.write_text(json.dumps({'repositories': [{'repository': repo,
                'repo_dir': str(self.repo), 'workspace_root': str(self.root / 'trees'), 'allow_merge': True}]}),
                encoding='utf-8')
            blocked = self.call('landing', pipeline.LAND, merge=True)
            self.assertEqual(blocked.get('state'), 'awaiting_human_ready', blocked)
            self.assertIn('Waiting for the authorized operator', self.call('landing', pipeline.LAND)['error'])
            waiting = self.binding.store.read(self.run_id)
            self.assertEqual(_candidate(waiting, self.caller), (None, None))
            self.assertIn('请求重试转 Ready', ready_form(waiting, 'fixture'))
            path = f'/p/default/runs/{self.run_id}'
            with (patch.dict(os.environ, operator.SETTINGS),
                  operator.fixtures.serving(data_root=self.profile) as url):
                status, _, html = operator.request(url, 'GET', path, {operator.PROXY: operator.TOKEN})
                self.assertEqual(status, 200)
                self.assertIn('等待人工处理 Ready：', html)
                form = re.search(rf'<form method="post" action="{self.run_id}/retry-ready">(.*?)</form>', html)
                self.assertIsNotNone(form)
                assert form is not None
                posted = dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)">', form[1]))
                endpoint = path + '/retry-ready'
                self.assertEqual(operator.request(url, 'POST', endpoint, operator.HEADERS,
                                                  urlencode(dict(posted, csrf='invalid')))[0], 403)
                self.assertEqual(operator.request(url, 'POST', endpoint, operator.HEADERS, urlencode(posted))[0], 303)
                self.assertEqual(operator.request(url, 'POST', endpoint, operator.HEADERS, urlencode(posted))[0], 409)
                self.assertEqual(len(ready_attempts), 3)  # HTTP only registers a request.
            self.assertIn('已记录一次重试请求', ready_form(self.binding.store.read(self.run_id), 'fixture'))
            with patch.object(pipeline.gh, '_gh', side_effect=pipeline.gh.TransientNetworkError('readback EOF')):
                failure = self.call('landing', pipeline.LAND, retry_ready=True)
                self.assertEqual(failure.get('error_kind'), 'transient_network_error', failure)
            waiting = self.binding.store.read(self.run_id)
            self.assertIn('已记录一次重试请求', ready_form(waiting, 'fixture'))
            self.assertEqual(_candidate(waiting, self.caller), (None, None))
            pending = self.call('landing', pipeline.LAND, retry_ready=True)
            self.assertEqual(pending.get('state'), 'github_checks_pending_or_blocked', pending)
            current = self.binding.store.read(self.run_id)
            self.assertEqual(ready_form(current, 'fixture'), '')
            markers = [row for row in current['decisions']
                       if row['kind'] == 'delivery_write_intent' and row.get('write_key') == 'ready:' + final_head]
            self.assertEqual([r['ready_attempt'] for r in markers], [1, 2, 3, 4])
            self.assertEqual(markers[1]['ready_retry_of'], markers[0]['call_id'])
            self.assertEqual(markers[-1]['ready_retry_of'], markers[2]['call_id'])
            self.assertTrue(markers[-1]['ready_operator_request'])
            self.assertEqual(operations, [('draft', 1), ('draft', 2), ('close', 1), ('ready', 2)])
            ci_pass = True
            landed = self.call('landing', pipeline.LAND, merge=True)
            self.assertTrue(landed.get('ready'), landed)
            self.assertEqual(operations[-1], ('merge', 2))
            self.assertEqual(git(self.remote, 'rev-parse', 'main'), self.base)
            self.assertEqual(git(self.remote, 'rev-parse', 'develop'), new_base)
            self.assertEqual(git(self.remote, 'show', new['policy']['base_branch'] + ':change.txt'), 'revised')

    def test_generic_revision_approval_and_verified_git_landing(self):
        git(self.repo, 'remote', 'set-url', 'origin', 'https://github.com/Org/repo.git')
        result = self.binding.run(self.caller, {'workflow_name': entry.GENERIC}, CAPABILITIES)
        self.run_id = result['run_id']
        self.cwd = self.root / 'trees' / self.run_id
        self.assertEqual(result['execution_scope']['repository'], 'Org/repo')
        self.assertEqual(result['execution_scope']['tracker'], 'none')
        self.assertEqual(result['execution_scope']['workflow_config']['landing']['landing_mode'], 'manual')
        git(self.cwd, 'remote', 'set-url', 'origin', str(self.remote))
        self.submit('intake', 'claim')
        self.assertIn('error', self.call('intake', BIND, issue_id='TEST-4'))
        self.submit('intake', 'success', {'work_content': 'Modify change.txt'})
        self.submit('prepare', 'claim')
        git(self.cwd, 'switch', '-qc', 'work-demo')
        raw_git = pipeline._git
        def local_git(cwd, *args):
            if args[:3] == ('remote', 'add', 'origin'):
                args = (*args[:3], str(self.remote))
            return raw_git(cwd, *args)
        with (patch.multiple(pipeline.gh, _origin=Mock(), _gh=Mock(return_value=repo_settings('org/REPO'))),
              patch.object(pipeline, '_git', side_effect=local_git)):
            ready = self.call('prepare', pipeline.PREPARE, branch='work-demo')
            self.submit('prepare', 'success', {'call_id': ready['call_id']})
            for i in (1, 2):
                self.submit('develop', 'claim')
                (self.cwd / 'change.txt').write_text(f'candidate {i}\n')
                git(self.cwd, 'commit', '-qam', 'change')
                head = git(self.cwd, 'rev-parse', 'HEAD')
                produced = self.report('verification_report', {'command': 'git diff --check', 'exit_code': 0,
                                                                'head_sha': self.base})
                self.submit('develop', 'success', {'head_sha': head}, produced, accepted=False)
                git(self.cwd, 'diff', '--check', self.base, head)
                self.submit('develop', 'success', {'head_sha': head}, self.report('verification_report', {
                    'command': 'git diff --check', 'exit_code': 0, 'head_sha': head}))
                git(self.cwd, 'push', '-q', 'origin', 'work-demo')
                self.submit('review', 'claim')
                if i == 1:
                    self.submit('review', 'revise', {'reason': 'A test change is requested.'})
                    self.assertEqual(self.binding.store.read(self.run_id)['task_states']['develop'], 'P')
            pr = {'number': 4, 'state': 'open', 'merged': False, 'draft': True, 'node_id': 'fixture4',
                  'base': {'ref': 'main', 'sha': self.base, 'repo': {'full_name': 'Org/repo'}},
                  'head': {'ref': 'work-demo', 'sha': head, 'repo': {'full_name': 'Org/repo'}}}
            with patch.object(pipeline.gh, '_gh', return_value=pr), patch.object(pipeline, '_child_review',
                  side_effect=lambda snap, facts, op: {**facts, 'ready': op == 'fake-fixture-review'}):
                missing = self.call('review', pipeline.REVIEW, pr_number=4)
                self.assertEqual(missing['state'], 'hermes_review_required')
                self.submit('review', 'success', {'call_id': missing['call_id']}, accepted=False)
                review = self.call('review', pipeline.REVIEW, pr_number=4, operation_id='fake-fixture-review')
                self.submit('review', 'success', {'call_id': review['call_id']})
                self.submit('acceptance', 'claim')
                handoff = self.call('acceptance', pipeline.ACCEPT)
                self.assertIn('Landing: manual', handoff['clarify']['questions'][0]['question'])
                plan = self.report('validation_plan', {'head_sha': head, 'pr_url': handoff['pr_url'],
                         'features': 'text change', 'test_method': 'inspect tree', 'test_environment': 'local fixture'})
                self.ask(handoff, pipeline.APPROVE, 'altered', alter=True)
                self.submit('acceptance', 'success', {'call_id': handoff['call_id']}, plan, accepted=False)
                self.ask(handoff, pipeline.DECLINE, 'declined')
                self.submit('acceptance', 'success', {'call_id': handoff['call_id']}, plan, accepted=False)
                legacy_block(self.binding.store, self.run_id, 'acceptance', 'blocked', {'reason': 'Waiting for explicit merge approval'})
                before = self.binding.store.read(self.run_id)
                self.binding.resume_human_reply(self.caller, 'chat', 'test-submission')
                self.assertEqual(self.binding.store.read(self.run_id), before)
                with self.assertRaisesRegex(ValueError, 'ordinary'):
                    self.binding.store.unblock(self.run_id, 'acceptance', expected_revision=before['revision'])
                self.assertEqual(self.binding.store.read(self.run_id), before)
                runs = self.binding.list(self.caller, 'workflow_run')['runs']
                assert isinstance(runs, list)
                blocker = runs[0]['blocker']
                self.assertEqual(blocker['arguments'], handoff['clarify'])
                self.ask(handoff, pipeline.APPROVE, 'approved')
                self.submit('acceptance', 'success', {'call_id': handoff['call_id']}, plan)
                self.submit('landing', 'claim')
                self.assertIn('Waiting', self.call('landing', pipeline.LAND)['error'])
                with (patch.object(pipeline.gh, '_ready_for_review', side_effect=lambda *_: pr.update(draft=False)) as ready,
                      patch.object(pipeline.gh, '_cli') as merge):
                    handoff = self.call('landing', pipeline.LAND, merge=True)
                    self.assertEqual(handoff.get('state'), 'manual_landing_required', handoff)
                    self.assertFalse(handoff['draft'])
                    ready.assert_called_once_with(self.cwd, 'fixture4')
                    merge.assert_not_called()
                git(self.repo, 'merge', '--no-ff', '--no-edit', 'work-demo')
                landed = git(self.repo, 'rev-parse', 'HEAD')
                git(self.repo, 'push', '-q', 'origin', 'main')
                pr.update(state='closed', merged=True, merge_commit_sha=landed)
                proof = self.call('landing', pipeline.LAND)
                self.assertEqual(proof.get('merge_sha'), landed, proof)
                self.submit('landing', 'success', {'call_id': proof['call_id']})
                self.submit('report', 'claim')
                report = self.call('report', pipeline.REPORT, summary='Delivered test file with clean Git diff.')
                self.submit('report', 'success', {'call_id': report['call_id']})
        self.assertEqual(set(self.binding.store.read(self.run_id)['task_states'].values()), {'S'})
        self.assertEqual(git(self.remote, 'show', 'main:change.txt'), 'candidate 2')
