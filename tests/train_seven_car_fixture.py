"""Disposable seven-issue history: local delivery pins, real queue, mocked Actions transport."""

from dataclasses import replace
from datetime import datetime, timezone
from uuid import uuid4

import test_train_actions_await as actions
from test_merge_train_flow import TrainScenario, git
from train_single_fixture import prepared

from evolis.core.session_binding import Caller
from evolis.storage.train_dispatch import DispatchIndex
from evolis.train.graph import PROMOTE
from evolis.workflows.merge_train import dispatch
from evolis.workflows.merge_train.fleet import Fleet

__all__ = ['SevenPack', 'sources']


def sources(letters):
    return [f'{ord(letter) - ord("A") + 1:032x}' for letter in letters]


class _SeedFleet(Fleet):
    """Adapt the numbered Git fixture to non-numeric arrival order, only during add."""

    def __init__(self, fleet, singles):
        super().__init__(fleet.storage)
        self.revision = fleet.read().revision
        self.singles = singles

    def add(self, expected, node):
        if node.run_id != f'{expected + 1:032x}':
            raise ValueError('Unexpected numbered delivery')
        return super().add(self.revision, replace(node, no_pack=node.run_id in self.singles))


class SevenPack(actions.PackAwaitTests):
    source_numbers = (1, 2, 5, 3, 4)
    separate = False

    def fixture(self, issue, number, *, pending=False):
        fleet = self.fleet
        self.fleet = _SeedFleet(fleet, sources('AE' if self.separate else 'A'))
        try:
            return super().fixture(issue, number, pending=pending)
        finally:
            self.fleet = fleet

    def prepare(self, *, conflict=False):
        # This hook runs after the inherited setup commits the Actions policy.
        self.index = DispatchIndex(self.fleet.storage.database)
        self.fleet.configure(self.fleet.read().revision, 2)
        self.landings: dict[str, tuple[str, str]] = {}
        self.declare_waiters()
        self.expect_batches('A', *(['B', 'E'] if self.separate else ['BE']), 'CD')
        self.waiting('AB')
        self.single('A', '0.3.32')
        self.waiting('B')
        if self.separate:
            self.expect_batches('B', 'E', 'CD')
            self.single('B', '0.3.33')
            self.admit_waiters()
            self.expect_batches('E', 'CD', 'FG')
            self.single('E', '0.3.34')
            self.expect_batches('CD', 'FG')
        else:
            self.expect_batches('BE', 'CD')
        self.request = self.preview()
        return super().prepare(conflict=conflict)

    def declare_waiters(self):
        self.promos = {n['source_run_id']: n['node_id'] for n in self.fetch('dag')['nodes']
                       if n['workflow_id'] == PROMOTE}
        parents = [self.promos[k] for k in sources('AB')]
        self.waiters = {}
        for number in (6, 7):
            issue = str(uuid4())
            heat = self.post(self.intent(issue, after=parents))['resource_ref']
            self.waiters[number] = (issue, heat)
            self.promos[f'{number:032x}'] = self.post(self.intent(issue, PROMOTE, [heat]))['resource_ref']
        self.edges = self.fetch('dag')['edges']

    def waiting(self, letters):
        dag = self.fetch('dag')
        if dag['edges'] != self.edges:
            self.fail('Grouping rewrote a hard edge')
        blocked = [self.promos[k] for k in sources(letters)]
        rows = {n['node_id']: n for n in dag['nodes']}
        for _, heat in self.waiters.values():
            state = rows[heat]['eligibility']
            if (state['blocked_by'] != blocked or state['eligible'] != (not blocked)
                    or ('bind' in state['actions']) != (not blocked)):
                self.fail((letters, state))
            if blocked and state['reason'] != 'waiting_for_landing':
                self.fail('A pause or queue position masked the dependency')

    def admit_waiters(self):
        self.waiting('')
        self.base = git(self.repo, 'rev-parse', 'develop')
        for number, (issue, heat) in self.waiters.items():
            key = self.fixture(issue, number)
            self.ids.append(key)
            self.post(self.change('bind', node_id=heat, generation=1, run_id=key))

    def expect_batches(self, *groups):
        expected = [sources(group) for group in groups]
        view = self.fetch('assembly')
        actual = [[car['source_run_id'] for car in batch['cars']] for batch in view['batches']]
        queue = [list(batch) for batch in self.fleet.read().plan.batches]
        if (view != self.cli('assembly', 'show') or actual != expected or queue != expected
                or view['dispatch_slot'] or view['first_batch_comparison']['status'] != 'aligned'):
            self.fail((groups, actual, queue, view['first_batch_comparison']))

    def single(self, letter, version):
        # Only the single-car manifest and smoke are fixtures; admission is not mocked.
        queue = self.fleet.read()
        key, = sources(letter)
        node = next(n for n in queue.state.nodes if n.run_id == key)
        pin = node.pinned_car()
        source = dict(run_id=key, branch=pin.branch, head_sha=pin.head, tag=pin.fixed_tag)
        base = git(self.repo, 'rev-parse', 'develop')
        path = self.root / ('single-' + letter)
        git(self.repo, 'worktree', 'add', '--detach', str(path), base)
        git(path, 'merge', '--no-ff', '--no-edit', pin.head)
        head = TrainScenario.commit_file(path, 'pyproject.toml', f'[project]\nversion = "{version}"')
        pack = uuid4().hex
        tree = git(path, 'rev-parse', 'HEAD^{tree}')
        manifest = dict(pack_id=pack, version=version, target='develop', queue_revision=queue.revision,
                        base_sha=base, head_sha=head, tree_sha=tree, sources=[source], ejected=[], ejection_reasons={})
        self.index.record_pack(pack, prepared(self.root, manifest))
        dispatch.reserve_dispatch(self.root, self.fleet, queue.revision, pack)
        owner = self.index.bind('develop', pack, uuid4().hex)
        if letter in 'AB':
            self.waiting('AB' if letter == 'A' else 'B')
        git(self.repo, 'merge', '--ff-only', head)
        self.fleet.finish_dispatch(owner, dict(status='passed', fixed_tag=version, merge_sha=head, tree_sha=tree))
        self.credit(letter, owner, head)

    def credit(self, letters, owner, head):
        keys = sources(letters)
        if self.landings.keys() & set(keys) or [s['run_id'] for s in owner['sources']] != keys:
            self.fail('Duplicate or reordered landing')
        self.landings.update(dict.fromkeys(keys, (owner['promotion_run_id'], head)))
        self.check_writeback()

    def check_writeback(self):
        dag = self.fetch('dag')
        if dag['edges'] != self.edges or dag != self.cli('dag', 'show'):
            self.fail('Edge drift or inconsistent DAG readback')
        rows = {n['node_id']: n for n in dag['nodes']}
        nodes = {n.run_id: n for n in self.fleet.read().state.nodes}
        if set(nodes) != set(self.ids):
            self.fail('Unexpected source set')
        for key, node in nodes.items():
            row = rows[self.promos[key]]
            expected = self.landings.get(key, (None, None))
            if (row['source_run_id'] != key or (node.promotion_run_id, node.landing_sha) != expected
                    or (node.status == 'landed') != (key in self.landings)
                    or (row['lifecycle'] == 'landed') != (key in self.landings)
                    or row['landing_receipt'] != expected[1]):
                self.fail((key, expected, row))
            if key in self.landings and row['run_id'] != expected[0]:
                self.fail('Shared promotion did not write back to the original source')

    def next_pair(self):
        # Keep the same Profile and repository, but give each Pack a new session and provider attempt.
        self.request = self.preview()
        self.caller = Caller(uuid4().hex, uuid4().hex)
        super().prepare(conflict=False)
        self.original = self.plan()['plan']
        self.trigger = self.original['trigger_id']
        self.port.reset_mock()
        self.deliver.reset_mock()
        run = self.run_data['id'] + 1
        repo = self.original['repository']
        self.response = dict(workflow_run_id=run, run_url=f'https://api.github.com/repos/{repo}/actions/runs/{run}',
                             html_url=f'https://github.com/{repo}/actions/runs/{run}')
        head = self.original['head_sha']
        created = datetime.fromtimestamp(self.now, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        self.run_data.update(id=run, head_sha=head, head_branch='pack-' + self.trigger, created_at=created,
                             display_title='Evolis Pack: ' + self.trigger)
        self.job.update(id=int(self.job['id']) + 1, run_id=run, head_sha=head)
        self.commit = dict(sha=head, tree={'sha': self.original['tree_sha']})

    def prepare_grant(self, plan, branch):
        return dict(super().prepare_grant(plan, branch), after_run_id=self.run_data['id'] - 1)

    def read_path(self, key):
        path = f"actions/runs/{self.run_data['id']}"
        if key == path:
            return self.run_data
        if key == path + '/attempts/1/jobs?per_page=100':
            return self.rows
        if key.startswith('actions/runs/'):
            self.fail('Readback requested an earlier provider attempt')
        return super().read_path(key)
