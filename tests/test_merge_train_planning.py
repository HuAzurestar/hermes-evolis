"""Deterministic batching and fault isolation checks for the merge train."""

import unittest

from evolis.workflows.merge_train.planning import Car, LineRange, Risk, batches, isolate, risk
from evolis.workflows.merge_train.topology import Topology

__all__: list[str] = []


class MergeTrainTopologyTest(unittest.TestCase):
    def test_only_pinned_primary_release_and_develop_inputs(self):
        release = Car('release-20261204000000-abc', 'a' * 40)
        develop = Car('develop', 'b' * 40)
        Topology.validate('develop', (release,))
        Topology.validate('main', (develop,))
        with self.assertRaisesRegex(ValueError, 'topology|requires'):
            Topology.validate('main', (release,))
        with self.assertRaisesRegex(ValueError, 'pinned'):
            Topology.validate('main', (Car('develop', 'b'),))
        with self.assertRaisesRegex(ValueError, 'primary'):
            Topology.validate('develop', (release,), repo_key='secondary')


class MergeTrainPlanningTest(unittest.TestCase):
    def test_overlap_connects_transitively_and_dependencies_order_the_batch(self):
        root = Car('release-z', 'root', (LineRange('app.py', 1, 5),))
        child = Car('release-a', 'child', (LineRange('app.py', 5, 8),), (root.branch,))
        third = Car('release-b', 'third', (LineRange('app.py', 8, 11),))
        separate = Car('release-w', 'separate', (LineRange('other.py', 1, 11),))
        assert risk(root, child) == Risk(1, True)
        assert risk(root, third) == Risk(0, False)
        assert risk(root, separate) == Risk(0, False)
        expected = batches((root, child, third, separate))
        assert expected == batches((third, separate, child, root))
        assert len(expected) == 2
        ordered = next(batch for batch in expected if root in batch)
        assert set(ordered) == {root, child, third}
        assert ordered.index(root) < ordered.index(child)

    def test_invalid_dependencies_fail_closed(self):
        left = Car('release-a', 'a', dependencies=('release-b',))
        right = Car('release-b', 'b', dependencies=('release-a',))
        with self.assertRaisesRegex(ValueError, 'cycle'):
            batches((left, right))
        with self.assertRaisesRegex(ValueError, 'absent'):
            batches((left,))
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            batches((right, right))

    def test_isolates_one_bad_car_with_logarithmic_number_of_checks(self):
        cars = tuple(Car(f'release-{index}', str(index)) for index in range(128))
        bad = cars[91]
        probes: list[tuple[Car, ...]] = []

        def verify(batch: tuple[Car, ...]) -> bool:
            probes.append(batch)
            return bad not in batch

        assert isolate(cars, verify) == bad
        assert len(probes) <= 9
        assert probes[-1] == tuple(car for car in cars if car != bad)

    def test_interaction_only_and_multiple_faults_are_not_auto_ejected(self):
        first, second, third = tuple(Car(f'release-{item}', item) for item in 'abc')
        cars = (first, second, third)
        assert isolate(cars, lambda batch: not {first, third} <= set(batch)) is None
        assert isolate(cars, lambda batch: not {first, third} & set(batch)) is None
