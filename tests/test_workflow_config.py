import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import evolis.multica_integration as multica
from evolis.core.config import workflow_config as config
from evolis.core.config.snapshot import ConfigStore
from evolis.asset_install import AssetManager, CAPABILITIES
from evolis.project_context import freeze_project_context, load_projects
from evolis.session_binding import Caller, SessionBinding
from evolis.workspace import EVOLIS, EVOLIS_REPO, GENERIC, WorkspaceError

REPO = 'example/paper'
WORKSPACE = '11111111-1111-4111-8111-111111111111'
OTHER = '22222222-2222-4222-8222-222222222222'
AGENT = '33333333-3333-4333-8333-333333333333'
HUMAN = '44444444-4444-4444-8444-444444444444'
ISSUE = '55555555-5555-4555-8555-555555555555'
PROJECT = '66666666-6666-4666-8666-666666666666'
SERVER = 'https://tracker.example.test/team'


class WorkflowConfigTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_default_math_paper_landing_rejects_non_merge_methods(self):
        for method in ('squash', 'rebase'):
            override = {'schema': config.SCHEMA, 'landing_mode': 'direct', 'merge_method': method}
            with self.subTest(method=method), self.assertRaisesRegex(WorkspaceError, 'merge-commit method'):
                config.validate_override(override, 'math-paper')
            review_only = {**override, 'enable_paper_landing': False}
            self.assertEqual(config.validate_override(review_only, 'math-paper'), review_only)

    def write(self, filename, data):
        path = self.root / 'evolis' / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding='utf-8')
        return path

    def save(self, workflow=GENERIC, **overrides):
        return config.save_override(self.root, workflow, {'schema': config.SCHEMA, **overrides})

    def multica(self):
        multica.save_config(self.root, {'enabled': True, 'default_connection': 'paper', 'connections': {
            'paper': {'label': 'Paper', 'server_url': SERVER,
                      'auth': {'type': 'env', 'env_var': 'FIXTURE_TOKEN'}, 'workspace_policy': 'allowlist',
                      'allowed_workspace_ids': [WORKSPACE], 'roles': {WORKSPACE: {
                          'reviewer': {'agent_id': AGENT, 'platform': 'macos', 'label': 'Review'}}}}}})
        source = multica._load(self.root)
        assert source is not None
        return {'connection': 'paper', 'connection_fingerprint': multica._bound_fingerprint(source, 'paper'),
                'workspace_id': WORKSPACE, 'project_id': PROJECT, 'issue_id': ISSUE, 'identifier': 'TEST-1',
                'roles': source['connections']['paper']['roles'][WORKSPACE]}

    def test_invalid_overrides_do_not_replace_existing_config_or_echo_values(self):
        previous = self.save(landing_mode='manual')
        for bad in ({'schema': 'bad'}, {'auth': {'token': 'private-value'}}, {'repository': '../../private-value'},
                    {'multica_server_url': 'https://user:private-value@tracker.example.test'},
                    {'multica_server_url': SERVER + '?token=private-value'}, {'multica_cli_path': './multica'},
                    {'multica_workspace_id': 'private-value'}, {'landing_mode': 'invalid'}, {'merge_method': 'invalid'},
                    {'auto_ready_on_approve': 0}, {'require_remote_preview': 'false'}, {'lean_dir': '.'},
                    {'roles': {'admin': AGENT}}, {'roles': {'reviewer': {'agent_id': AGENT, 'token': 'private-value'}}}):
            with self.subTest(bad=bad):
                payload = {'schema': config.SCHEMA, **bad}
                with self.assertRaises(WorkspaceError) as error:
                    config.save_override(self.root, GENERIC, payload)
                self.assertNotIn('private-value', str(error.exception))
                self.assertEqual(config.load_override(self.root, GENERIC), previous)
        for workflow in ('../paper', 'verify-only'):
            with self.assertRaises(WorkspaceError):
                config.load_override(self.root, workflow)
        path = self.root / config.DIRECTORY / f'{GENERIC}.json'
        path.write_text('{"schema":"bad","schema":"evolis.workflow-config/v1"}', encoding='utf-8')
        with self.assertRaises(WorkspaceError):
            config.load_effective(self.root, GENERIC, REPO)

    def test_package_fallback_then_repository_grant_then_workflow_preference(self):
        self.write(f'{GENERIC}.json', {'repository': REPO, 'allow_merge': True, 'reviewer': 'legacy'})
        self.assertEqual(config.load_effective(self.root, GENERIC, REPO)['landing']['landing_mode'], 'direct')
        row = {'repository': REPO, 'repo_dir': 'repo', 'workspace_root': 'trees'}
        self.write('repositories.json', {'repositories': [row]})
        self.assertEqual(config.load_effective(self.root, GENERIC, REPO)['landing']['landing_mode'], 'manual')
        self.write('repositories.json', {'repositories': [{**row, 'allow_merge': True}]})
        self.save(landing_mode='manual', merge_method='rebase', auto_ready_on_approve=False)
        self.assertEqual(config.load_effective(self.root, GENERIC, REPO)['landing'],
                         {'landing_mode': 'manual', 'merge_method': 'rebase', 'auto_ready_on_approve': False})

    def test_project_inheritance_and_math_overlay(self):
        self.write('projects.json', {'global': {'trackers': 'global-tracker', 'hosts': 'global-host'}, 'projects': {
            'paper': {'repositories': {'main': REPO}, 'defaults': {'hosts': 'paper-host'},
                      'hosts': {'local': {'platform': 'macos', 'capabilities': ['lean']}},
                      'workflow_configs': {'math-paper': {'hosts': 'local'}}}}})
        inherited = freeze_project_context(load_projects(self.root), 'paper', config.MATH_PAPER, REPO)
        self.write('math-paper.json', {'repository': REPO, 'lean_dir': '.', 'tex_entry': 'old.tex',
                                       'reviewer_id': HUMAN, 'unrecognized': 'never-project-this'})
        self.save(config.MATH_PAPER, tex_entry='paper/main.tex', roles={'lean': AGENT})
        actual = config.load_effective(self.root, config.MATH_PAPER, REPO, inherited)
        self.assertEqual((actual['lean_dir'], actual['tex_entry'], actual['reviewer_id']), ('.', 'paper/main.tex', HUMAN))
        self.assertEqual(actual['roles'], {'lean': {'agent_id': AGENT}})
        self.assertEqual(actual['project_context']['resources'], {'repositories': REPO, 'hosts': 'local',
                                                                   'trackers': 'global-tracker'})
        self.assertEqual(actual['project_context']['host_policy']['platform'], 'macos')
        inherited['host_policy']['capabilities'].append('other')
        self.assertEqual(actual['project_context']['host_policy']['capabilities'], ['lean'])
        self.assertNotIn('never-project-this', json.dumps(actual))
        for value in ('../escape.tex', 'C:\\escape.tex', 'paper/CON.tex', 'not-tex.pdf'):
            with self.subTest(tex=value), self.assertRaisesRegex(WorkspaceError, 'path'):
                self.save(config.MATH_PAPER, tex_entry=value)
        self.save(config.MATH_PAPER, reviewer_id=AGENT, roles={'pdf-builder': AGENT})
        with self.assertRaisesRegex(WorkspaceError, 'human PDF reviewer'):
            config.load_effective(self.root, config.MATH_PAPER, REPO)

    def test_repository_landing_is_partial_case_insensitive_and_does_not_select_a_repository(self):
        self.save(landing_mode='manual', auto_ready_on_approve=False, repository_landing={
            REPO.upper(): {'merge_method': 'squash', 'landing_mode': 'direct'}})
        for repo, expected in ((REPO, ('direct', 'squash')), ('example/other', ('manual', 'merge')),
                               (None, ('manual', 'merge'))):
            with self.subTest(repo=repo):
                actual = config.load_effective(self.root, GENERIC, repo)
                self.assertEqual(actual['repository'], repo)
                self.assertEqual(actual['landing'], dict(zip(
                    ('landing_mode', 'merge_method', 'auto_ready_on_approve'), (*expected, False), strict=True)))
                self.assertNotIn('repository_landing', actual)

    def test_repository_landing_cannot_override_merge_grants_or_bypass_route_validation(self):
        for bad in (None, {'local:paper': {}}, {REPO: {}, REPO.upper(): {}}, {REPO: []},
                    {REPO: {'allow_merge': True}}, {REPO: {'merge_method': 'unknown'}},
                    {REPO: {'auto_ready_on_approve': 1}}, {REPO: {'landing_mode': 'unknown'}}):
            with self.subTest(bad=bad), self.assertRaises(WorkspaceError):
                self.save(repository_landing=bad)
        with self.assertRaisesRegex(WorkspaceError, 'merge-commit method'):
            self.save(config.MATH_PAPER, repository_landing={REPO: {'merge_method': 'squash'}})
        self.save(repository_landing={REPO: {'landing_mode': 'multica'}})
        with self.assertRaisesRegex(WorkspaceError, 'verified named Multica issue route'):
            config.load_effective(self.root, GENERIC, REPO, issue={'identifier': 'TEST-1'})

    def test_verified_multica_route_and_roles_without_credential_material(self):
        issue = self.multica()
        self.save(roles={'maintainer': OTHER}, landing_mode='multica', multica_connection='paper',
                  multica_workspace_id=WORKSPACE)
        with patch.dict(os.environ, {'FIXTURE_TOKEN': 'not-in-snapshot'}), patch.object(multica, '_read_json') as remote:
            actual = config.load_effective(self.root, GENERIC, REPO, issue=issue)
        remote.assert_not_called()
        self.assertEqual(actual['multica_server_url'], SERVER)
        self.assertEqual(actual['multica_workspace_id'], WORKSPACE)
        self.assertEqual(actual['roles'], {'reviewer': {'agent_id': AGENT, 'platform': 'macos'},
                                           'maintainer': {'agent_id': OTHER}})
        self.assertNotIn('FIXTURE_TOKEN', json.dumps(actual))
        self.assertNotIn('not-in-snapshot', json.dumps(actual))
        for overrides in ({'repository': 'other/repo'}, {'multica_connection': 'other'},
                          {'multica_workspace_id': OTHER}, {'multica_server_url': 'https://other.example.test'},
                          {'multica_cli_path': str(self.root / 'unchecked-multica')}):
            with self.subTest(overrides=overrides):
                self.save(**overrides)
                with self.assertRaisesRegex(WorkspaceError, 'match'):
                    config.load_effective(self.root, GENERIC, REPO, issue=issue)

    def test_three_bundled_runs_freeze_without_a_project_and_new_runs_read_new_settings(self):
        self.write('projects.json', {'global': {'trackers': 'profile-default'}, 'projects': {}})
        service = SessionBinding(self.root)
        before = {'require_remote_preview': True, 'auto_ready_on_approve': False, 'landing_mode': 'manual'}
        after = {'require_remote_preview': False, 'auto_ready_on_approve': True, 'landing_mode': 'direct'}
        for workflow, repo in ((GENERIC, REPO), (EVOLIS, EVOLIS_REPO), (config.MATH_PAPER, None)):
            with self.subTest(workflow=workflow):
                AssetManager(self.root).mutate('add', workflow)
                self.save(workflow, **before)
                scope = (workflow, repo, (self.root / 'repo', self.root / 'trees'), None)
                a, b = (Caller(f'{i}-{workflow}', 'fixture-route') for i in ('a', 'b'))
                with (patch('evolis.development_entry.development_selection', return_value=scope),
                      patch('evolis.run_store.create_workspace', return_value={})):
                    load = lambda caller: service.run(caller, {'workflow_name': workflow}, CAPABILITIES)['run_id']
                    first_id = load(a)
                    self.save(workflow, **after)
                    second_id = load(b)
                first = config.frozen(service.store.read(first_id))
                second = config.frozen(service.store.read(second_id))
                self.assertNotIn('project_context', first)
                self.assertEqual(first['resources']['trackers'], 'profile-default')
                self.assertIs(first['require_remote_preview'], True)
                self.assertEqual(first['landing']['landing_mode'], 'manual')
                self.assertIs(first['landing']['auto_ready_on_approve'], False)
                self.assertIs(second['require_remote_preview'], False)
                self.assertEqual(second['landing']['landing_mode'], 'direct')
                self.assertIs(second['landing']['auto_ready_on_approve'], True)
                if workflow == EVOLIS:
                    self.assertIs(service.store.read(first_id)['execution_scope']['review_only'], False)
                self.assertEqual(config.frozen({'execution_scope': {'repository': REPO}}), {})

    def test_default_project_is_not_a_workflow_resource_without_project_context(self):
        self.write('projects.json', {'global': {'hosts': 'default-host'}, 'default_project': 'app',
                                     'projects': {'app': {'repositories': {'app': EVOLIS_REPO}}}})
        policy = config.load_effective(self.root, EVOLIS, EVOLIS_REPO)
        self.assertEqual(policy['resources'], {'hosts': 'default-host', 'repositories': EVOLIS_REPO})

    def test_entry_routing_and_frozen_policy_share_one_project_generation(self):
        AssetManager(self.root).mutate('add', EVOLIS)
        issue = {**self.multica(), 'repository': EVOLIS_REPO}
        self.write('projects.json', {'global': {'trackers': 'admitted'}, 'projects': {}})
        store = ConfigStore(self.root, env={})
        self.addCleanup(store.close)
        session = SessionBinding(self.root, config_store=store)
        release_branch = 'release-20260101120000-abc'

        def select(*args, projects, **kwargs):
            self.assertEqual(projects[0]['trackers'], 'admitted')
            self.write('projects.json', {'global': {'trackers': 'reloaded'}, 'projects': {}})
            self.assertEqual(store.reload().project_registry()[0]['trackers'], 'reloaded')
            return EVOLIS, EVOLIS_REPO, None, issue

        with (patch('evolis.development_entry.development_selection', side_effect=select),
              patch('evolis.run_store.create_workspace', return_value={})):
            created = session.run(Caller('session', 'route'), {
                'issue_url': 'TEST-1', 'release_branch': release_branch, 'review_only': True,
            }, CAPABILITIES)
        self.assertIs(session.config, store)
        frozen = session.store.read(created['run_id'])['execution_scope']
        self.assertEqual(frozen['workflow_config']['resources']['trackers'], 'admitted')
        self.assertEqual(frozen['release_branch'], release_branch)
        self.assertIs(frozen['review_only'], True)
        self.assertIs(created['execution_scope']['review_only'], True)
        self.assertEqual(load_projects(self.root)[0]['trackers'], 'reloaded')

    def test_existing_preview_requirement_cannot_be_weakened_by_override(self):
        self.save(EVOLIS, require_remote_preview=False)
        self.assertIs(config.load_effective(self.root, EVOLIS, EVOLIS_REPO)['require_remote_preview'], False)
        self.write('preview.json', {})
        self.assertIs(config.load_effective(self.root, EVOLIS, EVOLIS_REPO)['require_remote_preview'], True)

    def test_changed_connection_cannot_retarget_issue_between_admission_and_freeze(self):
        issue = self.multica()
        settings = multica.load_config(self.root)
        settings['connections']['paper']['server_url'] = 'https://another.example.test'
        multica.save_config(self.root, settings)
        with self.assertRaisesRegex(WorkspaceError, 'changed after issue admission'):
            config.load_effective(self.root, GENERIC, REPO, issue=issue)

    def test_issue_run_freezes_project_route_and_only_overlays_role_bindings(self):
        AssetManager(self.root).mutate('add', GENERIC)
        issue = {**self.multica(), 'repository': REPO}
        self.write('repositories.json', {'repositories': [{'repository': REPO, 'repo_dir': 'repo',
                                                           'workspace_root': 'trees'}]})
        self.write('projects.json', {'projects': {'paper': {'repositories': {'app': REPO}, 'multica': [
            {key: issue[key] for key in ('connection', 'workspace_id', 'project_id')}]}}})
        self.save(roles={'reviewer': OTHER, 'maintainer': AGENT})
        service = SessionBinding(self.root)

        def selection(*args, routing, **kwargs):
            routing.update(repository=REPO, source='multica_project_mapping', project='paper')
            return GENERIC, REPO, None, issue

        with (patch('evolis.development_entry.development_selection', side_effect=selection),
              patch('evolis.run_store.create_workspace', return_value={})):
            run = service.run(Caller('test', 'route'), {'issue_url': 'TEST-1'}, CAPABILITIES)
        self.save(roles={'reviewer': AGENT})
        scope = service.store.read(run['run_id'])['execution_scope']
        self.assertEqual(scope['issue']['connection_fingerprint'], issue['connection_fingerprint'])
        self.assertEqual(scope['issue']['roles']['reviewer']['agent_id'], OTHER)
        self.assertEqual(scope['workflow_config']['roles']['maintainer']['agent_id'], AGENT)
        self.assertEqual(scope['project_context']['project'], 'paper')
