"""One disposable repository and Profile spanning the old tail and the replacement Pack."""

from uuid import uuid4

import test_train_actions_await as actions
import test_train_overtake as overtake
from test_merge_train_flow import TrainScenario, git
from train_single_fixture import prepared

from evolis.core.session_binding import Caller
from evolis.workflows.merge_train import dispatch

__all__ = ['FourCarPack']


class FourCarPack(actions.PackAwaitTests):
    """Fixture only: use the native Pack setup, but prepare on the fourth car's landed base."""

    choice = overtake.OvertakeTests.choice
    op: str
    last: str

    def prepare(self, *, conflict=False):
        if conflict:
            self.fail('Expected disjoint deliveries')
        # The parent setup has just committed the Actions policy to this local target.
        self.base = git(self.repo, 'rev-parse', 'develop')
        self.index, front, self.request = self.behind(deferred=True)
        self.op = self.request['operation_id']
        self.last = self.ids[-1]
        super().prepare(conflict=False)
        self.previous = self.plan()['plan']
        self.history = self.fetch('assembly/' + self.op)
        self.fleet.complete(front['queue_revision'], self.last)
        if (self.fetch('assembly-tail')['reservation']['cars'] != self.history['cars']
                or self.previous['base_sha'] != self.base or self.previous['operation_id'] != self.op):
            self.fail('The late delivery replaced the frozen tail')
        self.land_single(front)
        if 'error' not in self.plan() or not self.fetch('assembly/' + self.op)['stale']:
            self.fail('Old CI plan survived front retirement')
        self.port.dispatch.assert_not_called()
        self.advance_fourth()
        self.caller = Caller(uuid4().hex, uuid4().hex)
        self.request = self.preview()
        if self.request['ordered_source_run_ids'] != self.ids[1:3] or self.request['operation_id'] == self.op:
            self.fail('Expected a fresh preview of the original ordered pair')
        call = super().prepare(conflict=False)
        if 'error' not in self.plan(assembly_call_id=self.previous['assembly_call_id']):
            self.fail('Reused the retired assembly call')
        return call

    def land_single(self, owner):
        # Emulate the upstream merge and fixed-tag smoke in the fixture repository only.
        if owner['base_sha'] != git(self.repo, 'rev-parse', 'refs/heads/develop'):
            self.fail('A stale single cannot advance this fixture')
        if 'head_sha' in owner:
            git(self.repo, 'merge', '--ff-only', owner['head_sha'])
        else:
            git(self.repo, 'merge', '--no-ff', '--no-edit', owner['sources'][0]['head_sha'])
            self.bump(self.repo, owner['version'])
        head = git(self.repo, 'rev-parse', 'HEAD')
        self.fleet.finish_dispatch(owner, dict(status='passed', fixed_tag=owner['version'], merge_sha=head))
        return head

    @staticmethod
    def bump(path, version):
        return TrainScenario.commit_file(path, 'pyproject.toml', f'[project]\nversion = "{version}"')

    def advance_fourth(self):
        choice = self.choice()
        receipt = self.post(choice)
        view = self.cli('assembly', 'show')
        if (receipt['committed_revision'] != view['revision'] or view['dispatch_slot']
                or view['first_batch_comparison']['queue_source_run_ids'] != [self.last]):
            self.fail('Manual choice is not a reservation')
        queue = self.fleet.read()
        pin = next(node for node in queue.state.nodes if node.run_id == self.last).pinned_car()
        source = dict(run_id=self.last, branch=pin.branch, head_sha=pin.head, tag=pin.fixed_tag)
        base = git(self.repo, 'rev-parse', 'develop')
        path = self.root / 'isolated-fourth'
        git(self.repo, 'worktree', 'add', '--detach', str(path), base)
        git(path, 'merge', '--no-ff', '--no-edit', pin.head)
        head = self.bump(path, '0.3.33')
        key = uuid4().hex
        row = dict(pack_id=key, version='0.3.33', target='develop', queue_revision=queue.revision,
                   base_sha=base, head_sha=head, tree_sha=git(path, 'rev-parse', 'HEAD^{tree}'),
                   sources=[source], ejected=[], ejection_reasons={})
        self.index.record_pack(key, prepared(self.root, row))
        dispatch.reserve_dispatch(self.root, self.fleet, queue.revision, key)
        owner = self.index.bind('develop', key, uuid4().hex)
        self.new_base = self.land_single(owner)
        if self.new_base != head or self.index.current('develop'):
            self.fail('Fourth car did not retire its own slot')

    def check_rebuild(self):
        for field in ('operation_id', 'pack_run_id', 'assembly_call_id', 'trigger_id', 'selection_digest',
                      'base_sha', 'head_sha', 'tree_sha'):
            if self.original[field] == self.previous[field]:
                self.fail('Reused retired ' + field)
        record = self.assembly['assembly']
        if (self.original['base_sha'] != self.new_base or record['version'] != '0.3.34'
                or [entry['source_run_id'] for entry in record['merges']] != self.ids[1:3]):
            self.fail('Rebuild lost its landed base, version or batch order')
        for i in range(1, 5):
            if git(self.path, 'show', f'HEAD:change-{i}') != str(i):
                self.fail('Missing source in assembled tree')
        self.port.dispatch.assert_not_called()

    def check_history(self):
        old = self.cli('assembly', 'selection', self.op)
        if (not old['stale'] or old['dispatchable'] or old['dispatch_receipt'] is not None
                or any(old[k] != self.history[k] for k in ('cars', 'base_sha', 'plan_id', 'pack_run_id'))):
            self.fail('New promotion overwrote the historical selection')
        self.port.dispatch.assert_called_once()
        self.deliver.assert_called_once()
