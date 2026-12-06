import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import evolis.github_delivery as gh
from evolis.development_entry import RepositoryChoice, development_selection, issue_entities
from evolis.project_context import (PROJECTS, freeze_project_context, load_projects,
                                    project_route)
from evolis.session_binding import Caller, SessionBinding
from evolis.workspace import WorkspaceError

W = '11111111-1111-1111-1111-111111111111'
A = '22222222-2222-2222-2222-222222222222'
B = '33333333-3333-3333-3333-333333333333'
I = '44444444-4444-4444-4444-444444444444'
EV = 'HuAzurestar/hermes-evolis'
PAPER = 'example/paper'
EXTRA = 'example/extra'


def tracker(project):
    return {'connection': 'local', 'workspace_id': W, 'project_id': project}


class ProjectContextTests(unittest.TestCase):
    def setUp(self):
        base = TemporaryDirectory()
        self.addCleanup(base.cleanup)
        self.root = Path(base.name)
        self.file = self.root / PROJECTS
        self.file.parent.mkdir()
        self.data = {'global': {'hosts': 'default-host', 'trackers': 'default-tracker'}, 'projects': {
            'evolis': {'repositories': {'app': EV}, 'multica': [tracker(A)]},
            'paper': {'repositories': {'app': PAPER, 'docs': EXTRA}, 'multica': [tracker(B)],
                      'defaults': {'collaboration': 'paper-team', 'hosts': 'paper-host'},
                      'workflow_configs': {'generic-pr-development': {'hosts': 'review-host'}}},
        }}
        self.save()
        self.entries = {slug.casefold(): (slug, (self.root / slug, self.root / 'worktrees'), None)
                        for slug in (EV, PAPER, EXTRA)}
        self.issue = patch('evolis.development_entry.resolve_issue', return_value={
            **tracker(A), 'issue_id': I, 'identifier': 'TEST-10', 'repository': PAPER})
        self.read_issue = self.issue.start()
        self.addCleanup(self.issue.stop)
        for name, replacement in [('repository_registry', lambda _: self.entries),
                                  ('select_repository', lambda _, entries, repo: entries[repo.casefold()])]:
            p = patch(f'evolis.development_entry.{name}', side_effect=replacement)
            p.start()
            self.addCleanup(p.stop)

    def save(self):
        self.file.write_text(json.dumps(self.data), encoding='utf-8')

    def test_exact_project_overrides_workspace_default_and_scopes_aliases(self):
        self.assertEqual(development_selection(self.root, issue_url='TEST-10')[1], EV)
        self.read_issue.return_value.update(project_id=B)
        with self.assertRaises(RepositoryChoice) as error:
            development_selection(self.root, issue_url='TEST-10')
        self.assertEqual(error.exception.options, (EXTRA, PAPER))
        self.assertEqual(development_selection(self.root, issue_url='TEST-10', repository='app')[1], PAPER)
        with self.assertRaisesRegex(WorkspaceError, 'not in the mapped project'):
            development_selection(self.root, issue_url='TEST-10', repository=EV)
        self.read_issue.return_value.update(project_id=None)
        self.assertEqual(development_selection(self.root, issue_url='TEST-10')[1], PAPER)

    def test_host_input_alias_is_explicit_and_exact(self):
        for text in ('TEST-10 repo:APP', '仓库：APP TEST-10', 'TEST-10 repository=APP'):
            refs, repos, _ = issue_entities(text)
            self.assertEqual(refs, ('TEST-10',))
            self.assertEqual(repos, {'app'})
            self.assertEqual(development_selection(self.root, issue_url=next(iter(refs)),
                                                   repository=next(iter(repos)))[1], EV)
        self.assertEqual(issue_entities('TEST-10 `repo:app`')[1], set())
        self.assertEqual(issue_entities('TEST-10 repo:example/paper')[1], {PAPER})

    def test_session_captures_resolved_references_before_run_creation(self):
        (self.file.parent / 'repositories.json').write_text(json.dumps({'repositories': [
            {'repository': slug, 'repo_dir': slug, 'workspace_root': 'worktrees'}
            for slug in (EV, PAPER, EXTRA)
        ]}), encoding='utf-8')
        self.read_issue.return_value.update(project_id=B)
        issue = self.read_issue.return_value

        def update_during_intake(*_args, **_kwargs):
            self.data['projects']['paper']['workflow_configs']['generic-pr-development']['hosts'] = 'next-host'
            self.save()
            return issue

        self.read_issue.side_effect = update_during_intake
        session = SessionBinding(self.root)
        with patch.object(session.store, 'create') as create, patch('evolis.session_binding._view'):
            args = {'issue_url': 'TEST-10', 'repository': PAPER}
            with patch('evolis.core.config.snapshot.load_snapshot', side_effect=AssertionError('Run read config')):
                session.run(Caller('session', 'route'), args, None)
                frozen = create.call_args.kwargs['execution_scope']['project_context']
                session.run(Caller('second', 'route'), args, None)
                self.assertEqual(create.call_args.kwargs['execution_scope']['project_context'], frozen)
            session.config.reload()  # The same publication step used by the poller.
            with patch('evolis.core.config.snapshot.load_snapshot', side_effect=AssertionError('Run read config')):
                session.run(Caller('third', 'route'), args, None)
            new = create.call_args.kwargs['execution_scope']['project_context']
            self.assertEqual(new['resources']['hosts'], 'next-host')
        self.assertEqual(frozen, {'project': 'paper', 'workflow_config': 'generic-pr-development',
                                  'resources': {'hosts': 'review-host', 'trackers': 'default-tracker',
                                                'collaboration': 'paper-team', 'repositories': PAPER}})
        registry = load_projects(self.root)
        self.assertEqual(project_route(registry, tracker(B)), 'paper')
        self.assertEqual(freeze_project_context(registry, 'paper', 'generic-pr-development', PAPER)
                         ['resources']['hosts'], 'next-host')

    def test_api_auth_uses_only_the_selected_project_reference(self):
        one, two = 'EVOLIS_GITHUB_TOKEN_ONE', 'EVOLIS_GITHUB_TOKEN_TWO'
        self.data['projects']['evolis']['repository_auth'] = {EV.casefold(): one}
        self.data['projects']['paper']['repository_auth'] = {PAPER: two}
        self.save()
        registry = load_projects(self.root)
        snapshots = [{'execution_scope': {'project_context': freeze_project_context(registry, project, 'flow', repo)}}
                     for project, repo in (('evolis', EV), ('paper', PAPER), ('paper', EXTRA))]
        with patch.dict(os.environ, {one: 'fixture-one', two: 'fixture-two', 'GH_TOKEN': 'ambient'}, clear=True), \
             patch.object(gh.subprocess, 'run') as run:
            run.return_value.stdout = b'{}'
            for snapshot, expected in zip(snapshots, ('fixture-one', 'fixture-two', 'ambient')):
                with gh.project_github_scope(snapshot):
                    gh._gh(self.root, '/user')
                env = run.call_args.kwargs['env']
                self.assertEqual(env['GH_TOKEN'], expected)
                self.assertNotIn(one, env)
                self.assertNotIn(two, env)
            with gh.project_github_scope(snapshots[0]):
                del os.environ[one]
                with self.assertRaisesRegex(WorkspaceError, 'reference is unavailable'):
                    gh._gh(self.root, '/user')
            self.assertEqual(run.call_count, 3)
        self.assertNotIn('fixture-', json.dumps(snapshots))

    def test_invalid_registry_is_redacted_and_no_route_can_be_duplicate(self):
        self.data['projects']['paper']['multica'] = [tracker(A)]
        self.save()
        with self.assertRaisesRegex(WorkspaceError, '^Invalid evolis/projects.json\\.$'):
            load_projects(self.root)
        self.file.write_text('{"projects":{},"projects":{}}')
        with self.assertRaises(WorkspaceError):
            load_projects(self.root)
        self.data['projects']['paper']['multica'] = [tracker(B)]
        self.data['projects']['paper']['defaults']['token'] = 'secret-from-config'
        self.save()
        with self.assertRaisesRegex(WorkspaceError, '^Invalid evolis/projects.json\\.$'):
            load_projects(self.root)

    def test_absent_project_file_preserves_existing_named_default(self):
        self.file.unlink()
        self.assertEqual(load_projects(self.root), ({}, {}, {}))
        self.assertEqual(development_selection(self.root, issue_url='TEST-10')[1], PAPER)

    def resolve(self, **options):
        routing = {}
        _, slug, _, issue = development_selection(self.root, issue_url='TEST-10', routing=routing, **options)
        self.assertEqual(routing['repository'], slug)
        return slug, routing['source'], issue

    def test_native_resource_filters_unregistered_and_child_binding_is_unchanged(self):
        self.read_issue.return_value.update(project_id=None, routing_project_id=B,
                                            project_repos=['unregistered/other', EXTRA.upper()],
                                            routing_description=EV)
        slug, source, issue = self.resolve()
        self.assertEqual((slug, source, issue['project_id']), (EXTRA, 'multica_project_resource', None))
        self.assertNotIn('routing_project_id', issue)
        self.assertNotIn('project_repos', issue)
        self.assertEqual(self.resolve(repository=PAPER)[:2], (PAPER, 'explicit'))

    def test_ambiguous_native_resources_do_not_fall_back_to_unrelated_defaults(self):
        self.read_issue.return_value.update(project_id=None, routing_project_id=I,
                                            project_repos=[PAPER, EXTRA], routing_description=EV)
        for profile_default, connection_default in (('evolis', None), (None, EV), ('evolis', EV)):
            with self.subTest(profile=profile_default, connection=connection_default):
                self.data.pop('default_project', None)
                if profile_default:
                    self.data['default_project'] = profile_default
                self.save()
                self.read_issue.return_value['repository'] = connection_default
                with self.assertRaises(RepositoryChoice) as choice:
                    self.resolve()
                self.assertEqual(set(choice.exception.options), {PAPER, EXTRA})
        self.assertEqual(self.resolve(repository=EXTRA)[:2], (EXTRA, 'explicit'))

    def test_project_rule_and_default_outrank_body(self):
        self.data['projects']['evolis']['match'] = {'title_prefix': 'Evolis |'}
        self.data['default_project'] = 'paper'
        self.data['projects']['paper']['defaults']['repositories'] = 'app'
        self.save()
        self.read_issue.return_value.update(project_id=None, repository=None, routing_description=EXTRA,
                                            routing_title='Evolis | Fix startup')
        self.assertEqual(self.resolve()[:2], (EV, 'project_rule'))
        self.read_issue.return_value['routing_title'] = 'Other issue'
        self.assertEqual(self.resolve()[:2], (PAPER, 'default_project'))
        self.assertEqual(self.resolve(repository=EXTRA)[:2], (EXTRA, 'explicit'))

    def test_body_whitelist_fallback_and_conflict(self):
        self.file.unlink()
        self.read_issue.return_value.update(project_id=None, repository=None)
        for body in (f'Repo: `{EV}`.', f'See {EV.upper()}.', f'[repo](https://github.com/{EV}.git)'):
            with self.subTest(body=body):
                self.read_issue.return_value['routing_description'] = body
                self.assertEqual(self.resolve()[:2], (EV, 'issue_body_allowlist'))
                self.assertEqual(self.resolve(repository=PAPER)[:2], (PAPER, 'explicit'))
        for body in ('unregistered/other', f'{EV}, {PAPER}', f'https://example.com/{EV}',
                     f'{EV}/tree/main', f'{EV}.backup'):
            with self.subTest(body=body), self.assertRaises(RepositoryChoice) as choice:
                self.read_issue.return_value['routing_description'] = body
                self.resolve()
            self.assertEqual(set(choice.exception.options), {EV, PAPER, EXTRA})
            self.assertNotIn('routing_description', choice.exception.issue)

    def test_session_records_automatic_source_without_serializing_issue_content(self):
        self.file.unlink()
        self.read_issue.return_value.update(project_id=None, repository=None, routing_description=f'private {EV}')
        session = SessionBinding(self.root)
        with patch.object(session.store, 'create') as create, patch('evolis.session_binding._view', return_value={}):
            result = session.run(Caller('session', 'route'), {'issue_url': 'TEST-10'}, None)
        scope = create.call_args.kwargs['execution_scope']
        self.assertEqual(result['repository_resolution'], {'repository': EV, 'source': 'issue_body_allowlist'})
        self.assertEqual(scope['repository_resolution'], result['repository_resolution'])
        self.assertNotIn('private', json.dumps(scope))
        self.assertNotIn('project_context', scope)

    def test_host_policy_is_frozen_and_disallows_userinfo_or_embedded_tokens(self):
        preview = {'exposure_mode': 'tailscale', 'public_origin': 'https://example.ts.net:8443',
                   'allowed_tailscale_users': ['tester@example.test'], 'ports': [8443],
                   'path_prefix': '/qa'}
        self.data['projects']['paper']['hosts'] = {'review-host': {'platform': 'linux',
                                                                  'capabilities': ['uv'], 'preview': preview}}
        self.save()
        frozen = freeze_project_context(load_projects(self.root), 'paper', 'generic-pr-development', PAPER)
        self.assertEqual(frozen['host_policy']['preview'], preview)
        for origin in ('https://user:secret@example.ts.net', 'https://example.ts.net/?token=secret',
                       'http://example.ts.net', 'https://example.ts.net:65536'):
            with self.subTest(origin=origin), self.assertRaises(WorkspaceError):
                preview['public_origin'] = origin
                self.save()
                load_projects(self.root)
