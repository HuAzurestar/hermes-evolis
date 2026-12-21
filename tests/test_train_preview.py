"""Read-only plan diagnostics over the real CLI, loopback HTTP and temporary train store."""

from uuid import uuid4

import test_train_board as board

from evolis.storage.train_dispatch import DispatchIndex
from evolis.train.graph import PROMOTE

__all__: list[str] = []


class PreviewTests(board.discovery.DashboardHTTPCase):
    browser_site = board.BoardTest.browser_site
    cli = board.BoardTest.cli
    post = board.BoardTest.post
    fetch = board.BoardTest.fetch
    intent = board.BoardTest.intent
    change = board.BoardTest.change
    fixture = board.BoardTest.fixture

    def setUp(self):
        super().setUp()
        assets = board.AssetManager(self.root)
        for workflow in (board.HEAT, PROMOTE):
            assets.mutate('install', workflow)
        self.site = self.browser_site(self.root, True)
        self.headers = {'Origin': self.site.removesuffix(board.runtime.MOUNT), 'Cookie': 'operator=fixture',
                        'Sec-Fetch-Site': 'same-origin', 'X-Evolis-CSRF': self.server.run_action_token}
        self.project = str(uuid4())
        self.fleet = board.Fleet(board.QueueStorage(board.Database.for_profile(self.root), 'develop'))

    def pair(self, number, *, parents=(), single=False):
        issue = str(uuid4())
        heat = self.post(self.intent(issue, after=parents))['resource_ref']
        promo = self.post(self.intent(issue, PROMOTE, [heat]))['resource_ref']
        if not parents:
            key = self.fixture(issue, number, no_pack=single)
            self.post(self.change('bind', node_id=heat, generation=1, run_id=key))
        return heat, promo

    def compare(self, status, preview, queue, reason=None, action=None):
        before = self.fleet.storage.snapshot()
        view = self.fetch('assembly')
        if view != self.cli('assembly', 'show') or self.fleet.storage.snapshot() != before:
            self.fail('Read changed state or CLI and HTTP disagree')
        expected = dict(status=status, reason=reason, suggested_action=action,
                        preview_source_run_ids=[f'{i:032x}' for i in preview],
                        queue_source_run_ids=None if queue is None else [f'{i:032x}' for i in queue])
        if view['first_batch_comparison'] != expected or not view['preview_only']:
            self.fail((view['first_batch_comparison'], expected))
        return [[int(member['source_run_id'], 16) for member in batch['members']] for batch in view['batches']]

    def test_empty_unlinked_and_paused_are_distinct(self):
        self.compare('empty', [], [])
        self.fixture(str(uuid4()), 1)
        self.compare('conflict', [], [1], 'unlinked_source', 'review_bindings')
        self.fleet.set_pause(1, paused=True, reason='fixture')
        self.compare('unavailable', [], None, 'paused', 'inspect_pause')

    def test_hard_edge_wait_is_not_a_priority_problem(self):
        heat, promo = self.pair(1)
        _, prior = self.pair(2)
        self.post(self.change('set_deps', node_id=promo, generation=1, after=[heat, prior]))
        self.compare('conflict', [2], [1, 2], 'waiting_for_landing', 'wait_for_landing')

    def test_seven_sources_after_a_land_compare_be_cd_and_e_alone(self):
        self.fleet.configure(0, 2)
        _, a = self.pair(1, single=True)
        _, b = self.pair(2)
        _, e = self.pair(5)
        self.pair(3)
        self.pair(4)
        waits = [self.pair(i, parents=[a, b])[0] for i in (6, 7)]
        if self.compare('aligned', [1], [1]) != [[1], [2, 5], [3, 4]]:
            self.fail('Unexpected seven-issue baseline')
        edges = self.fetch('dag')['edges']
        index = DispatchIndex(self.fleet.storage.database)
        rev = self.fleet.read().revision
        key = uuid4().hex
        index.record_pack(key, dict(pack_id=key, target='develop', queue_revision=rev, version='0.3.32',
                                    sources=[dict(run_id=f'{1:032x}')]))
        edit = self.fleet.storage.snapshot()['board']['last_edit']
        index.dispatch_single('develop', rev, index.pack(key) or {}, board_edit=edit)
        owner = index.bind('develop', key, uuid4().hex)
        self.fleet.finish_dispatch(owner, dict(status='passed', fixed_tag='0.3.32', merge_sha='a' * 40))
        self.compare('aligned', [2, 5], [2, 5])
        self.post(self.change('set_policy', node_id=e, generation=1, no_pack=True, priority=0))
        batches = self.compare('conflict', [2], [2, 5], 'different_no_pack', 'review_no_pack')
        if batches != [[2], [5], [3, 4]]:
            self.fail('Expected E alone without reordering C+D')
        dag = self.fetch('dag')
        if dag['edges'] != edges or [n['eligibility']['blocked_by'] for n in dag['nodes']
                                    if n['node_id'] in waits] != [[b], [b]]:
            self.fail('Preview changed dependencies or unlocked F/G before B landed')
        generation = next(n['generation'] for n in dag['nodes'] if n['node_id'] == e)
        self.post(self.change('set_policy', node_id=e, generation=generation, no_pack=False, priority=0))
        self.compare('aligned', [2, 5], [2, 5])
