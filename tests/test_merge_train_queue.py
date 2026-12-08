"""Scheduler regressions for the production train DAG."""

import unittest
from dataclasses import replace

from evolis.workflows.merge_train.planning import Car, LineRange
from evolis.workflows.merge_train.queue import RunNode, Status, plan_queue

__all__: list[str] = []


def _node(number: int, *after: int, status: Status = 'completed') -> RunNode:
    suffix = f'{number:03x}'
    car = Car(f'release-20261209000000-{suffix}', f'{number:040x}', fixed_tag=f'0.3.29.20261209000000.{suffix}')
    return RunNode(f'M{number}', car, tuple(f'M{i}' for i in after), status)


class QueueTest(unittest.TestCase):
    def rejected(self, pattern, nodes, **kwargs):
        try:
            plan_queue(nodes, **kwargs)
        except ValueError as exc:
            message = str(exc)
        else:
            self.fail(f'Expected invalid graph: {pattern}')
        assert pattern in message

    def test_issue_dag_admission(self):
        nodes = [
            _node(1), _node(2, 1), _node(3, 2, status='pending'), _node(4, 3, 7), _node(5),
            _node(6, 5, status='pending'), _node(7, 6), _node(8, 4, status='pending'), _node(9, 8, status='pending'),
        ]
        first = plan_queue(nodes)
        assert first.ready == ('M1', 'M2', 'M5')
        assert first.blocked['M4'] == ('M3', 'M7')
        nodes[5] = replace(nodes[5], status='completed')
        second = plan_queue(nodes)
        assert second.ready == ('M1', 'M2', 'M5', 'M6', 'M7')
        assert second.blocked['M4'] == ('M3',)

    def test_conflicts_no_pack_and_priority_cannot_reorder_dependencies(self):
        line = (LineRange('src/module.py', 10, 12),)
        a, b, c, d, e = _node(1), _node(2, 1), _node(3), _node(4), _node(5)
        a = replace(a, car=replace(a.car, changes=line))
        b = replace(b, car=replace(b.car, changes=line), priority=10)
        c = replace(c, priority=1, no_pack=True)
        plan = plan_queue([a, b, c, d, e])
        assert plan.ready == ('M3', 'M1', 'M2', 'M4', 'M5')
        assert plan.batches == (('M3',), ('M1',), ('M2', 'M4', 'M5'))

    def test_ejection_blocks_descendants_not_independent_runs(self):
        nodes = [_node(1, status='ejected'), _node(2, 1), _node(3)]
        assert plan_queue(nodes).ready == ('M3',)
        assert plan_queue(nodes).blocked['M2'] == ('M1',)

    def test_rejects_invalid_graph_and_mismatched_workflow(self):
        self.rejected('cycle', [_node(1, 2), _node(2, 1)])
        self.rejected('dependency', [_node(1, 2)])
        self.rejected('evolis-release-promote', [replace(_node(1), workflow_id='other')])
        self.rejected('unlanded', [_node(1), _node(2, 1, status='landed')])

    def test_main_allows_only_the_develop_car(self):
        node = RunNode('main', Car('develop', 'a' * 40, fixed_tag='0.3.30'), status='completed')
        assert plan_queue([node], target='main').batches == (('main',),)
        self.rejected('unique source branch', [node, replace(node, run_id='second')], target='main')
        self.rejected('release-', [_node(1)], target='main')
