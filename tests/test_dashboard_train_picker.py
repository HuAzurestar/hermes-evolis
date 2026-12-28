"""Exercise operator discovery and revisioned drafts through the Dashboard ASGI router."""

import asyncio
import json
from http import HTTPStatus
from threading import Event
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import UUID, uuid4

import test_fleet_sources as fixtures
import test_train_board as board
from fastapi import FastAPI

from evolis.connectors.multica import train_catalog
from evolis.gateway.github import GitHubRead
from evolis.storage.train_fleet import REPOSITORY
from evolis.surfaces.dashboard.dashboard_runs import ProfileViews
from evolis.surfaces.dashboard_api.routes import router
from evolis.surfaces.train_board import TrainBoard
from evolis.surfaces.train_control import TrainControl

__all__: list[str] = []

_BASE = '/api/v1/profiles/default/train/'
_OPERATOR = {'X-Evolis-Operator-Proxy': board.runtime.PROXY_TOKEN}


def _check(condition, message='Unexpected Train response'):
    if not condition:
        raise AssertionError(message)


class DashboardPickerTests(TestCase):
    seed = fixtures.SourceTests.seed
    save = fixtures.SourceTests.save

    def setUp(self):
        fixtures.SourceTests.setUp(self)
        named = self.root / 'profiles' / 'evolis'
        named.mkdir(parents=True)
        (named / 'config.yaml').write_text('{}')
        csrf = uuid4().hex
        self.app = FastAPI()
        self.app.include_router(router)
        self.app.state.dashboard = SimpleNamespace(
            authority='fixture.local', url='http://fixture.local', public_action_origin='https://operator.test',
            operator_proxy_token=board.runtime.PROXY_TOKEN, run_action_token=csrf,
            run_views=ProfileViews(self.root, 'default'))
        self.headers = {**_OPERATOR, 'Origin': 'https://operator.test', 'Sec-Fetch-Site': 'same-origin',
                        'X-Evolis-CSRF': csrf}
        self.scope = dict(connection='private', workspace_id=self.workspace)

    def request(self, method, target, headers, data=b''):
        return asyncio.run(self.async_request(method, target, headers, data))

    async def async_request(self, method, target, headers, data=b''):
        path, _, query = target.partition('?')
        fields = {'host': 'fixture.local', 'content-type': 'application/json', 'content-length': str(len(data)),
                  **headers}
        scope = dict(type='http', method=method, scheme='http', path=path, query_string=query.encode(),
                     client=('127.0.0.1', 12345), headers=[(k.lower().encode(), v.encode()) for k, v in fields.items()])
        messages = []

        async def receive():
            return {'type': 'http.request', 'body': data}

        async def send(message):
            messages.append(message)

        await self.app(scope, receive, send)
        return messages[0]['status'], b''.join(msg.get('body', b'') for msg in messages[1:])

    def post(self, data, leaf, expected=200):
        code, body = self.request('POST', _BASE + leaf, self.headers, json.dumps(data).encode())
        _check(code == expected, body)
        return json.loads(body)

    def read(self, leaf, expected=200, **params):
        code, body = self.request('GET', _BASE + leaf + '?' + urlencode(params), _OPERATOR)
        _check(code == expected, body)
        return json.loads(body)

    def test_operator_and_csrf_required_before_service_access(self):
        with (patch.object(TrainBoard, 'catalog') as catalog, patch.object(TrainBoard, 'pick') as pick,
              patch.object(TrainControl, 'edit_draft') as edit):
            for leaf in ('catalog', 'pick?kind=run', 'overview'):
                _check(self.request('GET', _BASE + leaf, {})[0] == HTTPStatus.FORBIDDEN)
            self.headers.pop('X-Evolis-CSRF')
            self.post({}, 'draft', 403)
            catalog.assert_not_called()
            pick.assert_not_called()
            edit.assert_not_called()

    def test_invalid_query_and_draft_rejected(self):
        for query in ('catalog?connection=private', 'catalog?workspace_id=' + self.workspace,
                      'catalog?root=/tmp', 'pick', 'pick?kind=invalid', 'pick?kind=run&kind=run',
                      'pick?kind=run&limit=0', 'pick?kind=run&limit=101', 'pick?kind=run&hot_only=1',
                      'pick?kind=run&keyword=' + 'x' * 161, 'pick?kind=run&cursor=invalid',
                      'pick?kind=github_pr', 'pick?kind=multica_issue'):
            _check(self.request('GET', _BASE + query, _OPERATOR)[0] == HTTPStatus.BAD_REQUEST, query)
        self.read('pick', 400, kind='run', **self.scope)
        data = dict(action='packing', expected_revision=0, idempotency_key=str(uuid4()), train_id=uuid4().hex,
                    no_pack=True)
        with patch.object(TrainControl, 'edit_draft') as edit:
            for invalid in (dict(no_pack='true'), dict(action='create'), dict(actor='admin'), dict(node_id='bad')):
                self.post(data | invalid, 'draft', 400)
            edit.assert_not_called()

    def test_failures_are_redacted_and_scoped(self):
        path = '/api/v1/profiles/unknown/train/catalog'
        with patch.object(TrainBoard, 'catalog') as catalog:
            _check(self.request('GET', path, _OPERATOR)[0] == HTTPStatus.NOT_FOUND)
            catalog.assert_not_called()
        with patch.object(TrainBoard, 'pick', side_effect=KeyError('private/path')):
            _check('private/path' not in str(self.read('pick', 503, kind='run')))
        with patch.object(TrainBoard, 'overview', side_effect=board.QueueChanged('private/path')):
            _check('private/path' not in str(self.read('overview', 409)))

    def test_catalog_and_github_tabs(self):
        project = dict(id=self.project, name='Launch', number=42, workspace_id=self.workspace)
        with (patch('evolis.surfaces.train_catalog.repository_registry', return_value={'one': (REPOSITORY, (), None)}),
              patch.object(train_catalog, 'workspace_reader', return_value=(['cli'], {}, 'private')),
              patch.object(train_catalog, 'read_json', return_value=[project]) as provider,
              patch.object(GitHubRead, 'train_page', return_value=('[]', False)) as github):
            local = self.read('catalog')
            provider.assert_not_called()
            _check(local['repositories'] == {REPOSITORY: ['develop', 'main']})
            _check('evolis' in local['profiles'])
            catalog = self.read('catalog', **self.scope)
            _check(catalog['projects'] == [dict(project_id=self.project, name='Launch', number='42')])
            _check(catalog['workspace'] == self.scope)
            for kind, resource in [('github_issue', 'issues'), ('github_pr', 'pulls'), ('git_tag', 'tags')]:
                page = self.read('pick', kind=kind, repository=REPOSITORY, limit=10)
                _check(page['association_only'] == (kind != 'github_issue'))
                github.assert_called_with(REPOSITORY, resource, 1, 100 if resource == 'tags' else 10)

    def test_tag_is_only_an_association(self):
        train = self.post(dict(action='create', name='Refs', expected_revision=0,
                               idempotency_key=str(uuid4())), 'fleet')
        query = dict(kind='git_tag', repository=REPOSITORY)
        tags = json.dumps([dict(ref='refs/tags/v1', object=dict(sha='a' * 40))])
        with (patch('evolis.surfaces.train_catalog.repository_registry', return_value={'one': (REPOSITORY, (), None)}),
              patch.object(GitHubRead, 'train_page', return_value=(tags, False))):
            item = self.read('pick', **query)['items'][0]
            change = dict(action='associate', train_id=train['train_id'], expected_revision=train['revision'],
                          idempotency_key=str(uuid4()), query=query, key=item['key'], version=item['version'])
            receipt = self.post(change, 'draft')
            _check(self.post(change, 'draft') == receipt)
            self.post(change | dict(idempotency_key=str(uuid4()), expected_revision=receipt['revision']), 'draft', 409)
        saved = self.read('overview', train_id=train['train_id'])['trains'][0]
        _check(saved['associations'] == [item] and not saved['nodes'])

    def test_run_page_and_draft_round_trip(self):
        self.seed(1)
        self.seed(2)
        filters = dict(kind='run', hot_only='true', limit=1)
        page = self.read('pick', **filters)
        hot = page['items'][0]
        _check(hot['can_bind'])
        second = self.read('pick', cursor=page['next_cursor'], **filters)
        _check(second['items'][0]['key'] != hot['key'])
        hot = next(row for row in [hot, *second['items']] if row['number'] == 'POLA-1')
        self.read('pick', 400, cursor=page['next_cursor'], kind='run', limit=1, hot_only='false')
        create = dict(action='create', name='Wave', expected_revision=0, idempotency_key=str(uuid4()))
        train = self.post(create, 'fleet')
        issue = dict(workspace_id=self.workspace, project_id=self.project, id=str(UUID(int=1)),
                     identifier='POLA-1', title='Feature 1')
        query = dict(kind='multica_issue', project_id=self.project)
        node = uuid4().hex
        with (patch.object(train_catalog, 'workspace_reader', return_value=(['cli'], {}, 'private')),
              patch.object(train_catalog, 'read_json', return_value=dict(issues=[issue], has_more=False)) as provider):
            item = self.read('pick', **query, **self.scope)['items'][0]
            change = dict(action='declare', train_id=train['train_id'], expected_revision=train['revision'],
                          idempotency_key=str(uuid4()), node_id=node, workflow='evolis-development',
                          query=dict(query, workspace=self.scope), key=item['key'], version=item['version'])
            _check(self.post(change | dict(version='0' * 64), 'draft', 409)['message'] == 'source_mismatch')
            receipt = self.post(change, 'draft')
            provider.reset_mock()
            _check(self.post(change, 'draft') == receipt)
            stale = change | dict(idempotency_key=str(uuid4()))
            _check(self.post(stale, 'draft', 409)['message'] == 'stale_revision')
            provider.assert_not_called()
        pack = dict(action='packing', train_id=train['train_id'], expected_revision=receipt['revision'],
                    idempotency_key=str(uuid4()), node_id=node, no_pack=True)
        packed = self.post(pack, 'draft')
        draft = self.read('overview', train_id=train['train_id'], group='all', limit=1)['trains'][0]['nodes'][0]
        _check(draft['placeholder'] and draft['run_id'] is None and draft['source'] == item)
        _check(self.read('overview', train_id=train['train_id'], group='history')['trains'][0]['nodes'] == [])
        _check(self.read('fleet', train_id=train['train_id'])['trains'][0]['nodes'][0]['no_pack'])
        bind = dict(action='bind', train_id=train['train_id'], expected_revision=packed['revision'],
                    idempotency_key=str(uuid4()), node_id=node, run_id=hot['native_id'], version=hot['version'])
        changed = self.post(bind | dict(version='0' * 64), 'draft', 409)
        _check(changed['message'] == 'source_mismatch')
        car = fixtures.Car('release-20261209000000-123', 'a' * 40, fixed_tag='0.3.66.20261209000000.123')
        pin = board.RunNode(hot['native_id'], car, status='completed')
        with (patch.object(train_catalog, 'workspace_reader', return_value=(['cli'], {}, 'private')),
              patch.object(train_catalog, 'read_issue_row', return_value=issue),
              patch('evolis.surfaces.train_control.register_source', return_value=pin)):
            _check(self.post(bind, 'draft')['action'] == 'bind')
        bound = self.read('overview', train_id=train['train_id'])['trains'][0]['nodes'][0]
        _check((bound['node_id'], bound['run_id']) == (node, hot['native_id']))

    def test_search_and_concurrent_snapshot(self):
        from concurrent.futures import ThreadPoolExecutor

        tags = [dict(ref=f'refs/tags/v{i}', object=dict(sha='b' * 40)) for i in range(100)]
        old = dict(ref='refs/tags/0.2.11', object=dict(sha='a' * 40))

        def search(_):
            return self.read('pick', kind='git_tag', repository=REPOSITORY, keyword='0.2.11', limit=5)

        with (patch('evolis.surfaces.train_catalog.repository_registry', return_value={'one': (REPOSITORY, (), None)}),
              patch.object(GitHubRead, '_page') as api, ThreadPoolExecutor(max_workers=4) as pool):
            api.side_effect = [(json.dumps([*tags, old]), False)]
            for result in pool.map(search, range(8)):
                _check(result['search_scope'] == 'repository')
                _check(result['items'][0]['source_url'] == f'https://github.com/{REPOSITORY}/tree/0.2.11')
            _check(api.call_count == 1)
            api.side_effect = None
            api.return_value = json.dumps(dict(items=[dict(number=3, id=7, title='body match')],
                                               incomplete_results=False)), False
            for kind, label in [('github_issue', 'issue'), ('github_pr', 'pr')]:
                params = dict(kind=kind, repository=REPOSITORY, keyword='a & b repo:other/repo')
                result = self.read('pick', **params)
                path = api.call_args.args[0]
                _check('/search/issues?' in path and f'is%3A{label}%20%22a%20%26' in path)
                _check(result['items'][0]['number'] == '#3')
                _check(self.read('pick', **params) == result)
            _check(api.call_count == 3)
            with patch('evolis.gateway.train_picker.monotonic', return_value=1e12):
                self.read('pick', **params)
            _check(api.call_count == 4)

    def test_slow_remote_pick_leaves_local_reads_available_on_same_event_loop(self):
        entered, release = Event(), Event()

        def provider(*_args):
            entered.set()
            _check(release.wait(5), 'Local request could not proceed during remote read')
            return b'[]', False

        async def scenario():
            path = _BASE + 'pick?kind=github_pr&repository=' + REPOSITORY
            remote = asyncio.create_task(self.async_request('GET', path, _OPERATOR))
            try:
                _check(await asyncio.to_thread(entered.wait, 3))
                code, _ = await self.async_request('GET', _BASE + 'pick?kind=run', _OPERATOR)
                _check(code == 200)
            finally:
                release.set()
                _check((await remote)[0] == 200)

        with (patch('evolis.surfaces.train_catalog.repository_registry', return_value={'one': (REPOSITORY, (), None)}),
              patch.object(GitHubRead, 'train_page', side_effect=provider)):
            asyncio.run(scenario())
