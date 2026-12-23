"""Real Train HTTP readback and safe failure codes on a disposable Profile."""
from http import HTTPStatus
from unittest.mock import patch
from uuid import uuid4

import test_train_preview as preview

from evolis.storage.train_queue import QueueChanged
from evolis.surfaces.train_board import TrainBoard

__all__: list[str] = []


class DashboardTrainControls(preview.board.discovery.DashboardHTTPCase):
    browser_site = preview.PreviewTests.browser_site
    fetch = preview.PreviewTests.fetch
    post = preview.PreviewTests.post
    change = preview.PreviewTests.change
    intent = preview.PreviewTests.intent

    def setUp(self):
        super().setUp()
        base = preview.board
        base.AssetManager(self.root).mutate('install', base.HEAT)
        self.site = self.browser_site(self.root, True)
        self.headers = {'Origin': self.site.removesuffix(base.runtime.MOUNT), 'Cookie': 'operator=fixture',
                        'Sec-Fetch-Site': 'same-origin', 'X-Evolis-CSRF': self.server.run_action_token}
        self.project = str(uuid4())

    def test_readback_conflicts_are_safe_and_not_server_errors(self):
        original = self.fetch('assembly')
        for method, leaf in [('assembly', 'assembly'), ('dag', 'dag'), ('selection', 'assembly/' + 'a' * 32)]:
            with patch.object(TrainBoard, method, side_effect=QueueChanged('private/path')):
                code, _, body = self.get('/api/v1/profiles/default/train/' + leaf)
                if code != HTTPStatus.CONFLICT or b'private/path' in body:
                    self.fail('Unexpected conflict or leaked details')
        if self.fetch('assembly') != original:
            self.fail('Read changed the assembly')

    def test_stale_generation_and_revision_cannot_mutate_the_board(self):
        initial = self.fetch('dag')
        result = self.post(self.intent(str(uuid4())))
        if result != self.fetch('operations/' + result['operation_id']):
            self.fail('Different committed operation')
        node = result['resource_ref']
        edit = self.change('set_policy', node_id=node, generation=1, priority=45, no_pack=True)
        self.post(edit)
        after = self.fetch('dag')
        if (after['queue_revision'] != initial['queue_revision']
                or after['nodes'][0]['generation'] != 1 + edit['generation']):
            self.fail('Wrong revision domain')
        for revision, expected in [(edit['expected_revision'], 'stale_revision'),
                                   (after['revision'], 'invalid_transition')]:
            body = edit | {'expected_revision': revision, 'idempotency_key': str(uuid4())}
            if self.post(body, expected=409)['message'] != expected or self.fetch('dag') != after:
                self.fail('Conflict not reconciled')
        self.post(self.change('remove', node_id=node, generation=2, confirm='remove-unstarted'))
        if self.fetch('dag')['nodes']:
            self.fail('Intent not removed')
