"""Scheduler regressions for the production train DAG."""

import unittest
from dataclasses import replace

from evolis.workflows.merge_train.fleet import FleetState, QueueSnapshot
from evolis.workflows.merge_train.planning import Car, LineRange
from evolis.workflows.merge_train.projections import SourceState, assembly_view, dag_view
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
        for index in (2, 7, 8):
            nodes[index] = replace(nodes[index], car=None, placeholder=True)
        sources: dict[str, SourceState] = {'M6': 'running'}
        dag = dag_view(QueueSnapshot(1, FleetState(tuple(nodes)), first), sources.__getitem__)
        lifecycle = {row['run_id']: row['lifecycle'] for row in dag['nodes']}
        assert lifecycle == {'M1': 'ready_to_board', 'M2': 'ready_to_board', 'M3': 'not_created',
                             'M4': 'waiting_for_predecessors', 'M5': 'ready_to_board', 'M6': 'running',
                             'M7': 'waiting_for_predecessors', 'M8': 'not_created', 'M9': 'not_created'}
        assert dag['startable'] == []
        nodes[5] = replace(nodes[5], status='completed')
        second = plan_queue(nodes)
        assert second.ready == ('M1', 'M2', 'M5', 'M6', 'M7')
        assert second.blocked['M4'] == ('M3',)

        nodes[:2] = [replace(node, status='landed') for node in nodes[:2]]
        snapshot = QueueSnapshot(3, FleetState(tuple(nodes)), plan_queue(nodes))
        dag = dag_view(snapshot, sources.__getitem__)
        rows = {row['run_id']: row for row in dag['nodes']}
        assert rows['M2']['lifecycle'] == 'landed'
        assert rows['M2']['downstream'] == ['M3']
        assert rows['M7']['lifecycle'] == 'ready_to_board'
        assert rows['M7']['downstream'] == ['M4']
        assert dag['startable'] == ['M3']
        assert dag_view(replace(snapshot, state=replace(snapshot.state, paused=True)), sources.__getitem__)[
            'startable'] == []

    def test_conflicts_no_pack_and_priority_cannot_reorder_dependencies(self):
        line = (LineRange('src/module.py', 10, 12),)
        a, b, c, d, e = _node(1), _node(2, 1), _node(3), _node(4), _node(5)
        a = replace(a, car=replace(a.car, changes=line))
        b = replace(b, car=replace(b.car, changes=line), priority=10)
        c = replace(c, priority=1, no_pack=True)
        plan = plan_queue([a, b, c, d, e])
        assert plan.ready == ('M3', 'M1', 'M2', 'M4', 'M5')
        assert plan.batches == (('M3',), ('M1',), ('M2', 'M4', 'M5'))
        snapshot = QueueSnapshot(1, FleetState((a, b, c, d, e)), plan)
        first, second, third = assembly_view(snapshot)['batches']
        assert first['cars'][0]['no_pack']
        assert first['split'] is None
        assert second['split'] == {'reason': 'no_pack', 'related_run_ids': ['M3']}
        assert third['split'] == {'reason': 'line_overlap', 'related_run_ids': ['M1']}
        assert not third['can_prepack']
        assert third['waiting_for_landing'] == ['M1']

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
