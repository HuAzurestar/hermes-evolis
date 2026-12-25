"""Real operator proxy and listener; substitute only the upstream delivery probes."""

import json
from contextlib import closing
from http import HTTPStatus
from http.client import HTTPConnection
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

import test_fleet_sources as fixtures
import test_train_board as board

from evolis.workflows.merge_train import dispatch, sources
from evolis.workflows.release_promote import release_promotion

__all__: list[str] = []

_BASE = '/api/v1/profiles/default/train/'


def _change(action, prior=None, **data):
    result = dict(action=action, idempotency_key=str(uuid4()), expected_revision=0, **data)
    if prior:
        result.update(train_id=prior['train_id'], expected_revision=prior['revision'])
    return result


class FleetHttpTests(board.discovery.DashboardHTTPCase):
    browser_site = board.BoardTest.browser_site
    cli = board.BoardTest.cli
    post = board.BoardTest.post
    fetch = board.BoardTest.fetch

    def setUp(self):
        super().setUp()
        self.site = self.browser_site(self.root, True)
        self.headers = {'Origin': self.site.removesuffix(board.runtime.MOUNT), 'Cookie': 'operator=fixture',
                        'Sec-Fetch-Site': 'same-origin', 'X-Evolis-CSRF': self.server.run_action_token}
        self.fixture = fixtures.SourceTests()
        self.fixture.root = self.root
        self.fixture.project = str(uuid4())
        self.fixture.workspace = str(uuid4())

    def page(self, query='', expected=HTTPStatus.OK):
        url = urlsplit(self.site + _BASE + 'sources' + query)
        with closing(HTTPConnection(url.netloc, timeout=5)) as conn:
            conn.request('GET', url.path + '?' + url.query, headers=self.headers)
            reply = conn.getresponse()
            body = json.loads(reply.read())
            if reply.status != expected:
                self.fail((reply.status, body))
            return body

    def test_operator_only_blank_paging_select_and_exact_pin(self):
        if self.page()['items'] or self.fetch('fleet')['trains']:
            self.fail('Unexpected implicit default or source')
        if self.get(_BASE + 'sources')[0] != HTTPStatus.FORBIDDEN:
            self.fail('Direct source access')
        self.fixture.seed(1)
        run = self.fixture.seed(2)
        self.fixture.seed(3, project=str(uuid4()))
        query = '?limit=1&project=' + self.fixture.project
        page = self.page(query)
        second = self.page(query + '&cursor=' + page['next_cursor'])
        item, = second['items']
        if item['run_id'] != run['run_id'] or second['next_cursor'] or self.page('?issue=POLA-2')['items'] != [item]:
            self.fail('Unexpected candidate')
        if page != self.cli('fleet', 'sources', '--project', self.fixture.project, '--limit', '1'):
            self.fail('CLI search disagrees')
        for bad in ('?limit=0', '?limit=101', '?limit=1&limit=1', '?issue=' + 'a' * 161,
                    '?cursor=' + page['next_cursor'], '?workspace=elsewhere'):
            self.page(bad, HTTPStatus.BAD_REQUEST)
        draft = self.post(_change('create', name='phase two'), 'fleet')
        add = _change('add', draft, run_id=item['run_id'], version=item['version'])
        with (patch.object(sources, 'github_origin', return_value=('origin', item['repository'])),
              patch.object(sources, 'require_github_origin'), patch.object(sources, 'changed_ranges', return_value=[]),
              patch.object(release_promotion, 'pin_heat', return_value=(item['head'], item['fixed_tag'])) as pin,
              patch.object(dispatch, 'check_batch') as gate):
            self.post({**add, 'version': 'e' * 64}, 'fleet', HTTPStatus.CONFLICT)
            pin.assert_not_called()
            added = self.post(add, 'fleet')
            if added != self.post(add, 'fleet'):
                self.fail('Different replay')
            pin.assert_called_once()
            gate.assert_called_once()
        entry, = self.cli('fleet', 'show')['trains']
        node, = entry['nodes']
        if (node['run_id'], node['head'], node['fixed_tag']) != (item['run_id'], item['head'], item['fixed_tag']):
            self.fail('Missing committed pin')
        self.post(_change('resume', added), 'fleet', HTTPStatus.CONFLICT)
        edit = _change('edit', added, name='phase two', target='develop', projects=[], profiles=[])
        edited = self.cli('fleet', 'apply', json.dumps(edit))
        started = self.post(_change('resume', edited), 'fleet')
        row, = self.fetch('fleet?train_id=' + started['train_id'])['trains']
        if row['paused'] or row['revision'] != started['revision'] or row['ready'] != [item['run_id']]:
            self.fail('Wrong running state')

    def test_authorization_and_stale_writes_cannot_advance_revision(self):
        create = _change('create', name='draft', target='develop')
        for invalid in ({'Origin': 'https://invalid.example'}, {'X-Evolis-CSRF': ''}):
            code, _ = board.runtime.post_json(self.site + _BASE + 'fleet', create, {**self.headers, **invalid})
            if code != HTTPStatus.FORBIDDEN:
                self.fail('Operator policy bypass')
        for invalid in ({'expected_revision': False}, {'expected_revision': '0'}, {'train_id': uuid4().hex},
                        {'profiles': ['../other']}, {'name': '   '}):
            self.post({**create, **invalid}, 'fleet', HTTPStatus.BAD_REQUEST)
        if self.fetch('fleet')['trains']:
            self.fail('Rejected mutation changed database')
        a = self.post(create, 'fleet')
        self.post(_change('resume', a), 'fleet')
        before = self.fetch('fleet')
        self.post(_change('pause', a, reason='stale'), 'fleet', HTTPStatus.CONFLICT)
        self.post({**create, 'name': 'changed'}, 'fleet', HTTPStatus.CONFLICT)
        if before != self.fetch('fleet') or before != self.cli('fleet', 'show'):
            self.fail('Inconsistent committed revision')
