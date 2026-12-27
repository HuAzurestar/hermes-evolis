"""Operator services use isolated Profiles and fake provider boundaries; no Dashboard routes."""

import json
from contextlib import contextmanager
from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import test_fleet_sources as fixtures
from pydantic import RootModel

from evolis.connectors.multica import multica_integration, train_catalog
from evolis.contracts.train_board import DeclareWorkflow
from evolis.contracts.train_fleet import FleetCommand, FleetView
from evolis.contracts.train_picker import DraftChange, Query, Workspace
from evolis.gateway.github import GitHubRead
from evolis.storage.database import Database
from evolis.storage.train_fleet import REPOSITORY
from evolis.storage.train_queue import QueueChanged, QueueStorage
from evolis.surfaces.train_board import TrainBoard
from evolis.surfaces.train_control import TrainControl
from evolis.workflows.merge_train.fleet import Fleet
from evolis.workflows.merge_train.planning import Car
from evolis.workflows.merge_train.queue import ExternalLanding, RunNode

__all__: list[str] = []


def _check(condition):
    if not condition:
        raise AssertionError('Unexpected Train projection')


@contextmanager
def _reject(error, message=''):
    try:
        yield
    except error as exc:
        _check(not message or str(exc) == message)
    else:
        raise AssertionError(f'Expected {error}: {message}')


def _pin(key):
    suffix = key[-3:]
    car = Car('release-20261209000000-' + suffix, 'a' * 40, fixed_tag='0.3.66.20261209000000.' + suffix)
    return RunNode(key, car, status='completed')


class PickerTests(TestCase):
    def setUp(self):
        seed = fixtures.SourceTests()
        seed.setUp()
        self.addCleanup(seed.doCleanups)
        self.seed = seed
        self.root = seed.root
        self.scope = Workspace(connection='private', workspace_id=seed.workspace)
        self.query = Query(kind='multica_issue', workspace=self.scope, project_id=seed.project)
        self.reader = self.replace(train_catalog, 'workspace_reader', (['cli'], {}, 'private'))
        self.provider = self.replace(train_catalog, 'read_json', {})
        self.train = {}

    def replace(self, module, method, value):
        mock = patch.object(module, method, return_value=value)
        self.addCleanup(mock.stop)
        return mock.start()

    def issue(self, number):
        return dict(workspace_id=self.scope.workspace_id, project_id=self.seed.project, id=f'00000000-0000-0000-0000-'
                    f'{number:012x}', identifier=f'POLA-{number}', title=f'Feature {number}', status='open')

    def test_local_project_routes(self):
        link = dict(connection='private', workspace_id=self.seed.workspace, project_id=self.seed.project)
        registry = self.root / 'evolis/projects.json'
        registry.parent.mkdir(exist_ok=True)
        registry.write_text(json.dumps(dict(projects=dict(evolis=dict(multica=[link], repositories=dict(app=REPOSITORY))))))
        local = TrainBoard.catalog(self.root).projects
        _check([(p.name, p.project_id) for p in local] == [('evolis', self.seed.project)])

    def test_profile_catalog_has_no_paths_and_scopes_projects(self):
        home = self.root / 'profiles' / 'qa'
        home.mkdir(parents=True)
        (home / 'config.yaml').touch()
        (home.parent / 'alias').symlink_to(home)
        project = dict(id=self.seed.project, name='Launch', number=42, workspace_id=self.seed.workspace)
        self.provider.return_value = [project]
        with patch('evolis.surfaces.train_catalog.repository_registry', return_value={'one': (REPOSITORY, (), None)}):
            data = TrainBoard.catalog(home, workspace=self.scope)
            _check(data.profiles == ['default', 'qa'])
            _check(data.repositories == {REPOSITORY: ['develop', 'main']})
            _check(data.projects[0].model_dump() == dict(project_id=self.seed.project, name='Launch', number='42'))
            _check(str(home) not in data.model_dump_json())
            project['workspace_id'] = str(uuid4())
            with _reject(ValueError, 'invalid_project_scope'):
                TrainBoard.catalog(home, workspace=self.scope)
        _check(not Database.for_profile(home).path.exists())

    def test_issue_page_filtered_to_empty_advances_by_raw_count_and_fences_generation(self):
        self.provider.return_value = dict(issues=[self.issue(1)], has_more=True)
        query = self.query.model_copy(update={'keyword': 'feature 2', 'limit': 1})
        first = TrainBoard.pick(self.root, query)
        _check((first.items, first.search_scope) == ([], 'current_page'))
        _check(first.next_cursor)
        nxt = query.model_copy(update={'cursor': first.next_cursor})
        self.provider.return_value = dict(issues=[self.issue(2)], has_more=False)
        second = TrainBoard.pick(self.root, nxt)
        _check(second.items[0].number == 'POLA-2')
        _check(second.next_cursor is None)
        argv = self.provider.call_args.args[0]
        _check(argv[argv.index('--offset') + 1] == '1')
        _check(self.seed.project in argv)
        with _reject(ValueError, 'invalid_source_cursor'):
            TrainBoard.pick(self.root, nxt.model_copy(update={'keyword': 'other'}))
        self.reader.return_value = (['cli'], {}, 'rotation')
        with _reject(ValueError, 'invalid_source_cursor'):
            TrainBoard.pick(self.root, nxt)
        self.provider.return_value = dict(issues=[{**self.issue(1), 'project_id': str(uuid4())}], has_more=False)
        with _reject(ValueError, 'invalid_project_scope'):
            TrainBoard.pick(self.root, query)

    def test_only_picker_can_consume_a_partial_github_response(self):
        api = GitHubRead(ValueError)
        with patch('evolis.gateway.github.HTTPSConnection') as connect:
            reply = connect.return_value.getresponse.return_value.__enter__.return_value
            reply.status = 200
            reply.getheader.return_value = '<next>; rel="next"'
            reply.read1.side_effect = [b'[]', b'']
            reply.length = 0
            with _reject(ValueError, 'incomplete_workflow_history'):
                api(['api', '--hostname', 'github.com', 'repos/team/repo/pulls/12'], 2)
            reply.read1.assert_not_called()
            _check(api.train_page(REPOSITORY, 'pulls', 1, 10) == (b'[]', True))

    def test_github_kind_switch_and_link_pagination(self):
        api = self.replace(GitHubRead, '_page', (b'[]', False))
        query = Query(kind='github_issue', repository=REPOSITORY)
        with (patch('evolis.surfaces.train_catalog.repository_registry', return_value={}),
              _reject(ValueError, 'invalid_repository_scope')):
            TrainBoard.pick(self.root, query)
        api.assert_not_called()
        issue = dict(id=42, number=7, title='Title')
        with patch('evolis.surfaces.train_catalog.repository_registry', return_value={'one': (REPOSITORY, (), None)}):
            mixed = [{**issue, 'pull_request': {}}, dict(id=41, number=6, title='First')]
            api.return_value = json.dumps(dict(items=mixed, incomplete_results=False)).encode(), True
            first = TrainBoard.pick(self.root, query)
            _check([item.number for item in first.items] == ['#6'])
            _check('is%3Aissue' in api.call_args.args[0])
            api.return_value = json.dumps(dict(items=[issue], incomplete_results=False)).encode(), False
            item = TrainBoard.pick(self.root, query.model_copy(update={'cursor': first.next_cursor})).items[0]
            _check('/issues?page=2&' in api.call_args.args[0])
            _check((item.number, item.native_id) == ('#7', '42'))
            api.return_value = json.dumps([issue]).encode(), False
            pr = TrainBoard.pick(self.root, Query(kind='github_pr', repository=REPOSITORY))
            _check('/pulls?' in api.call_args.args[0])
            _check(pr.association_only)
            _check(not pr.items[0].can_declare)
            _check(pr.items[0].key != item.key)
            api.return_value = json.dumps([dict(ref='refs/tags/v1', object={'sha': '1' * 40})]).encode(), False
            tag = TrainBoard.pick(self.root, Query(kind='git_tag', repository=REPOSITORY))
            _check('/git/matching-refs/tags/' in api.call_args.args[0])
            _check(tag.items[0].native_id == 'v1')
            _check(not tag.items[0].can_bind)

    def test_local_run_filter_keeps_hot_gate_and_profile_snapshot(self):
        first = self.seed.seed(1)
        first['updated_at'] = '2026-12-01T12:00:00Z'
        self.seed.save(first)
        another = self.seed.seed(2)
        another['updated_at'] = '2026-12-02T12:00:00Z'
        another['task_states']['landing'] = 'R'
        self.seed.save(another)
        query = Query(kind='run', limit=1)
        page = TrainBoard.pick(self.root, query)
        _check(page.items[0].native_id == another['run_id'])
        _check(not page.items[0].can_bind)
        with patch('evolis.gateway.train_picker.inspect_run') as read:
            _check(TrainBoard.pick(self.root, query) == page)
            read.assert_not_called()
        nxt = query.model_copy(update={'cursor': page.next_cursor})
        next_item = TrainBoard.pick(self.root, nxt).items[0]
        _check(next_item.can_bind and next_item.native_id == first['run_id'])
        _check(next_item.version == TrainBoard.search_sources(self.root)['items'][0]['version'])
        _check(TrainBoard.pick(self.root, Query(kind='run', hot_only=True)).next_cursor is None)
        _check(TrainBoard.pick(self.root, Query(kind='run', keyword='delivery 2')).items[0].number == 'POLA-2')
        another['summary'] = 'New'
        self.seed.save(another)
        with _reject(ValueError, 'invalid_source_cursor'):
            TrainBoard.pick(self.root, nxt)

    def send(self, action, **fields):
        cmd = dict(action=action, expected_revision=self.train.get('revision', 0),
                   idempotency_key=str(uuid4()), **fields)
        if self.train:
            cmd.update(train_id=self.train['train_id'])
        service = TrainControl(self.root, 'develop')
        if action in ('declare', 'bind', 'packing'):
            self.edit = RootModel[DraftChange].model_validate(cmd).root
            self.train = service.edit_draft(self.edit, actor='operator')
        else:
            self.train = service.control_fleet(RootModel[FleetCommand].model_validate(cmd).root, actor='operator')

    def declare(self, number, **fields):
        self.provider.return_value = dict(issues=[self.issue(number)], has_more=False)
        item = TrainBoard.pick(self.root, self.query).items[0]
        node = uuid4().hex
        self.send('declare', node_id=node, workflow='evolis-development', query=self.query, key=item.key,
                  version=item.version, **fields)
        return node

    def view(self):
        return TrainBoard.overview(self.root, train_id=self.train['train_id'])['trains'][0]

    def test_replay_cycle_revalidation_binding_and_rewire(self):
        self.send('create', name='Wave')
        one = self.declare(1, no_pack=True)
        receipt = self.train
        edit = self.edit
        two = self.declare(2, after=[one])
        before = self.view()
        _check(before['blockers'] == {'unbound': 1, 'dependencies': 1})
        _check(before['nodes'][0]['title'] == 'Feature 1')
        _check(before['nodes'][0]['run_id'] is None)
        self.provider.reset_mock()
        svc = TrainControl(self.root, 'develop')
        _check(svc.edit_draft(edit, actor='operator') == receipt)
        with _reject(QueueChanged, 'idempotency_conflict'):
            svc.edit_draft(edit.model_copy(update={'no_pack': False}), actor='operator')
        with _reject(QueueChanged, 'stale_revision'):
            svc.edit_draft(edit.model_copy(update={'idempotency_key': str(uuid4())}), actor='operator')
        self.provider.assert_not_called()
        with _reject(ValueError):
            self.send('dependencies', run_id=one, after=[two])
        _check(self.view() == before)
        self.seed.seed(1)
        hot = TrainBoard.pick(self.root, Query(kind='run')).items[0]
        current = self.replace(train_catalog, 'read_issue_row', self.issue(2))
        with _reject(QueueChanged, 'source_mismatch'):
            self.send('bind', node_id=one, run_id=hot.native_id, version=hot.version)
        current.return_value = self.issue(1)
        pin = _pin('123')
        with patch('evolis.surfaces.train_control.register_source', return_value=replace(pin, run_id=hot.native_id)):
            self.send('bind', node_id=one, run_id=hot.native_id, version=hot.version)
        first, second = self.view()['nodes']
        _check((first['node_id'], first['run_id'], first['number']) == (one, hot.native_id, 'POLA-1'))
        _check(first['no_pack'])
        _check(second['after'] == [hot.native_id] and second['after_node_ids'] == [one])
        _check(self.view()['ready'] == [hot.native_id])
        self.send('packing', node_id=one, no_pack=False)
        _check(not self.view()['nodes'][0]['no_pack'])
        FleetView.model_validate(TrainBoard.fleet(self.root))

    def test_train_and_node_overrides_survive_restart_and_reservation(self):
        self.send('create', name='Wave', target='develop')
        self.declare(3)
        a, b = '1' * 32, '2' * 32
        for key in (a, b):
            with patch('evolis.surfaces.train_control.resolve', return_value=_pin(key)):
                self.send('add', run_id=key, version='a' * 64)
        _check(self.view()['batches'] == [[a, b]])
        self.send('packing', node_id=a, no_pack=True)
        self.send('packing', no_pack=True)
        self.send('packing', no_pack=False)
        _check(self.view()['batches'] == [[a], [b]])
        self.send('packing', node_id=a, no_pack=False)
        _check(self.view()['batches'] == [[a, b]])
        self.send('packing', no_pack=True)
        _check(self.view()['batches'] == [[a], [b]])
        self.send('resume')
        self.send('reserve')
        with _reject(QueueChanged, 'target_reserved'):
            self.send('packing', no_pack=False)
        _check([r['action'] for r in self.view()['recent']] == ['reserve', 'resume'])
        _check(TrainBoard.overview(self.root, limit=1)['trains'][0]['recent'][0]['action'] == 'reserve')

    def test_prior_issue_page_cannot_substitute_a_changed_identity_or_type(self):
        self.send('create', name='Wave')
        self.provider.return_value = dict(issues=[self.issue(1)], has_more=False)
        pick = TrainBoard.pick(self.root, self.query).items[0]
        self.provider.return_value = dict(issues=[{**self.issue(1), 'title': 'New'}], has_more=False)
        args = dict(node_id=uuid4().hex, key=pick.key, version=pick.version, workflow='evolis-release-promote')
        with _reject(QueueChanged, 'source_mismatch'):
            self.send('declare', query=self.query, **args)
        with _reject(QueueChanged, 'issue_required'):
            self.send('declare', query=Query(kind='github_pr', repository=REPOSITORY), **args)
        _check(not self.view()['nodes'])

    def test_scope_denied_before_read_and_discovery_never_opens_outbox(self):
        conn = dict(label='Fixture', server_url='https://example.invalid', auth={'type': 'cli_profile'},
                    workspace_policy='allowlist', allowed_workspace_ids=[self.seed.workspace])
        cfg = dict(enabled=True, default_connection='private', connections={'private': conn})
        settings = self.root / 'evolis' / 'integrations' / 'multica.json'
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps(cfg), encoding='utf-8')
        rows = [dict(id=self.seed.workspace, slug='test')]
        with patch('evolis.gateway.multica.read_json', return_value=rows) as read:
            with _reject(ValueError):
                multica_integration.workspace_reader(self.root, 'private', str(uuid4()))
            read.assert_not_called()
            cmd, _, fingerprint = multica_integration.workspace_reader(self.root, 'private', self.seed.workspace)
            _check(type(cmd[0]) is str and bool(fingerprint))
            read.assert_called_once()
        _check(not Database.for_profile(self.root).path.exists())

    def test_first_editor_detects_concurrent_schema_creation_without_migrating(self):
        board = TrainBoard(self.root)
        db = Database.for_profile(self.root).path
        db.parent.mkdir(parents=True, exist_ok=True)
        db.touch()  # A concurrent writer has opened the database but not committed migration 1.
        edit = DeclareWorkflow.model_validate(dict(action='declare', expected_revision=0, idempotency_key=str(uuid4()),
                                                   project_id=self.seed.project, issue_id=str(uuid4()),
                                                   workflow_id='evolis-development', after=[]))
        with _reject(QueueChanged, 'stale_revision'):
            board.apply(edit, actor='operator')
        with _reject(OSError, 'migration_required'):
            TrainBoard(self.root)
        _check(not db.read_bytes())

    def test_legacy_landed_and_issue_title(self):
        run = self.seed.seed()
        details = dict(issue_id=self.issue(1)['id'], workspace_id=self.seed.workspace,
                       issue_content={'title': 'Launch'})
        run['decisions'].append(dict(kind='task_tool_finished', tool_name='evolis_multica_issue_details',
                                     status='ok', result=details))
        self.seed.save(run)
        fleet = Fleet(QueueStorage(Database.for_profile(self.root), 'develop'))
        node = _pin(run['run_id'])
        fleet.add(0, node)
        fleet.reconcile_landed(node.run_id, ExternalLanding('a' * 40, 'b' * 40, 'squash', 'plan', 1))
        _check(not TrainBoard.overview(self.root)['trains'][0]['nodes'])
        history = TrainBoard.overview(self.root, group='history')['trains'][0]['nodes']
        _check((history[0]['number'], history[0]['title']) == ('POLA-1', 'Launch'))
