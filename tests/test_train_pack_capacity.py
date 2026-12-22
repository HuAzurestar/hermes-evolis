"""Keep the stored train policy but never admit a batch wider than formal Actions CI."""

from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

import test_train_pack_intake as fixture

from evolis.workflows.merge_train import queue
from evolis.workflows.merge_train.planning import Car

__all__: list[str] = []


def cars():
    for number in range(1, 17):
        suffix = f'20261209000000-{number:03x}'
        car = Car('release-' + suffix, f'{number:040x}', fixed_tag='0.3.29.' + suffix.replace('-', '.'))
        yield queue.RunNode(str(number), car, status='completed')


class CapacityTests(TestCase):
    def test_policy_and_actions_boundaries_preserve_fifo(self):
        nodes = list(cars())
        for configured, width in ((1, 1), (2, 2), (3, 3), (4, 3), (16, 3)):
            plan = queue.plan_queue(nodes, max_pack_size=configured)
            ids = tuple(node.run_id for node in nodes)
            expected = tuple(ids[i:i + width] for i in range(0, len(ids), width))
            if plan.batches != expected or plan.ready != ids:
                self.fail((configured, plan))
            if any(not b or b.reason != 'size_limit' for b in plan.boundaries[1:]):
                self.fail(plan.boundaries)

    def test_invalid_policy_is_not_clamped_into_validity(self):
        for invalid in (True, 0, 17):
            try:
                queue.plan_queue(cars(), max_pack_size=invalid)
            except ValueError as exc:
                if 'pack size' not in str(exc):
                    raise
            else:
                self.fail(invalid)

    def test_no_pack_still_wins_at_capacity(self):
        nodes = list(cars())[:6]
        nodes[3] = replace(nodes[3], no_pack=True)
        plan = queue.plan_queue(nodes, max_pack_size=16)
        if plan.batches != (('1', '2', '3'), ('4',), ('5', '6')):
            self.fail(plan)
        if any(not b or b.reason != 'no_pack' for b in plan.boundaries[1:]):
            self.fail(plan.boundaries)


class CapacityIntakeTests(fixture.PackFixture):
    source_numbers = (1, 2, 3, 4)

    def test_config_round_trip_preview_and_exact_claim(self):
        first = self.ids[:3]
        if self.request['ordered_source_run_ids'] != first:
            self.fail('Default policy must also respect the Actions limit')
        self.fleet.configure(self.fleet.read().revision, 16)
        state = self.fleet.read()
        if (state.state.max_pack_size, state.plan.batches) != (16, (tuple(first), tuple(self.ids[3:]))):
            self.fail(state)
        view = self.fetch('assembly')
        if view != self.cli('assembly', 'show') or view['first_batch_comparison']['status'] != 'aligned':
            self.fail(view)
        front, rest = view['batches']
        if rest['split_reason'] != 'size_limit' or [c['source_run_id'] for c in rest['cars']] != self.ids[3:]:
            self.fail(rest)
        pins = [{k: car[k] for k in ('node_id', 'generation')} for car in front['cars'] + rest['cars']]
        edit = self.change('preview', ordered_nodes=pins, expected_target_epoch=view['target_epoch'],
                           plan_id=front['plan_id'])
        self.post(edit, 'assembly', expected=409)
        if view != self.fetch('assembly'):
            self.fail('Rejected preview changed the board')
        request = self.preview()
        _, invoke, accept = self.session()
        self.remote.reset_mock()
        for ids, error in ((self.ids, 'pack_capacity_exceeded'), (first[:2], 'stale_batch')):
            result = invoke(request | {'ordered_source_run_ids': ids})
            if result.get('error') != error:
                self.fail(result)
        self.remote.assert_not_called()
        result = invoke(request)
        if not result.get('ready') or result['selection']['ordered_source_run_ids'] != first:
            self.fail(result)
        if not accept(result['call_id'])['accepted']:
            self.fail('Exact three-car claim did not revalidate')

    def test_legacy_preview_is_readable_but_cannot_be_claimed_or_truncated(self):
        # Persist an old four-car operation, then restore the current planner before any claim.
        with patch.object(queue, 'ACTIONS_PACK_LIMIT', 4):
            old = self.preview()
        if old['ordered_source_run_ids'] != self.ids:
            self.fail(old)
        path = 'operations/' + old['operation_id']
        receipt = self.fetch(path)
        before = self.fleet.storage.snapshot()
        _, invoke, _ = self.session()
        self.remote.reset_mock()
        if invoke(old).get('error') != 'pack_capacity_exceeded':
            self.fail('Old preview was eligible')
        if invoke(old | {'ordered_source_run_ids': self.ids[:3]}).get('error') != 'stale_plan':
            self.fail('Truncating the old request must not authorize a new plan')
        self.remote.assert_not_called()
        if self.fetch(path) != receipt or self.fleet.storage.snapshot() != before:
            self.fail('Legacy evidence or train state changed')
