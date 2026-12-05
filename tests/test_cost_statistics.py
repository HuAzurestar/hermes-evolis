import unittest
from datetime import datetime, timezone
from decimal import Decimal
from typing import get_args

from evolis.core.cost import RunStatisticsInput, summarize_statistics
from evolis.ports.trajectory import EVENT_SCHEMA, ErrorClass, FrictionCode, TokenUsage, TrajectoryCost, TrajectoryEvent


def _event(run_id, *, kind='diagnostic', **fields):
    return TrajectoryEvent(schema=EVENT_SCHEMA, ts=datetime(2026, 1, 1, tzinfo=timezone.utc),
                           run_id=run_id, event_type=kind, account_label='never_expose', **fields)


class CostStatisticsTests(unittest.TestCase):
    def test_event_totals_use_observed_runtime_and_model(self):
        run = RunStatisticsInput('a', workflow='develop', model='planned', agent_runtime='hermes')
        result = summarize_statistics([run], [
            _event('a', host_runtime='pi', model_id='actual', cost=TrajectoryCost(usd=0.01, source='reported')),
            _event('a', host_runtime='pi', model_id='actual', cost=TrajectoryCost(usd=0.02, source='reported')),
            _event('a', host_runtime='multica:reviewer', model_id='other', tokens=TokenUsage(input=10),
                   error_class='timeout'),
        ])
        groups = {(row.dimension, row.value): row for row in result.event_totals}
        self.assertNotIn(('model', 'planned'), groups)
        self.assertEqual(groups['workflow', 'develop'].known_cost_usd, Decimal('0.03'))
        self.assertEqual(groups['agent_runtime', 'pi'].priced_events, 2)
        self.assertIsNone(groups['model', 'other'].known_cost_usd)
        self.assertEqual(groups['model', 'other'].unpriced_usage_events, 1)
        self.assertEqual(groups['agent_runtime', 'multica:reviewer'].error_classes, {'timeout': 1})

    def test_all_kpis_weighted_with_run_denominators(self):
        runs = [
            RunStatisticsInput('a', completed=True, friction_complete=True, wasted_turns=0, total_turns=2,
                               human_wait_ms=0, total_run_ms=50),
            RunStatisticsInput('b', completed=True, friction_complete=True, wasted_turns=3, total_turns=8,
                               human_wait_ms=10, total_run_ms=150),
            RunStatisticsInput('c', completed=False, friction_complete=True, wasted_turns=1, total_turns=10,
                               human_wait_ms=30, total_run_ms=200),
        ]
        events = [_event('b', kind='friction_detected', friction_code=code) for code in ('F4', 'F7', 'F7')]
        result = summarize_statistics(runs, events).overall
        self.assertEqual(result.runs_observed, 3)
        self.assertEqual(result.completion_rate, 2 / 3)
        self.assertEqual(result.friction_free_first_pass_rate, 1 / 3)
        self.assertEqual(result.friction_density, 1)
        self.assertEqual(result.waste_rate, 0.2)
        self.assertEqual(result.human_wait_rate, 0.1)
        self.assertEqual(result.silent_false_run_count, 1)
        self.assertEqual(result.friction_codes, {'F4': 1, 'F7': 2})

    def test_three_independent_groupings_and_all_codes(self):
        runs = [RunStatisticsInput('a', workflow='develop', model='model-a', agent_runtime='hermes',
                                   completed=True, friction_complete=True),
                RunStatisticsInput('b', workflow='develop', model='model-b', agent_runtime='pi',
                                   completed=False, friction_complete=True),
                RunStatisticsInput('c', completed=True, friction_complete=True)]
        errors, friction = get_args(ErrorClass), get_args(FrictionCode)
        events = [_event('a', error_class=error) for error in errors]
        events += [_event('a', kind='friction_detected', friction_code=code) for code in friction]
        events += [_event('b', kind='friction_detected', friction_code='F7', error_class='state_desync'),
                   _event('outside', kind='friction_detected', friction_code='F7', error_class='timeout')]
        result = summarize_statistics(iter(runs), iter(events))
        self.assertEqual(result.overall.runs_observed, 3)
        self.assertEqual(result.overall.error_classes, {**dict.fromkeys(errors, 1), 'state_desync': 2})
        self.assertEqual(result.overall.friction_codes, {**dict.fromkeys(friction, 1), 'F7': 2})
        self.assertEqual(result.overall.silent_false_run_count, 2)
        groups = {(row.dimension, row.value): row.metrics for row in result.breakdowns}
        self.assertEqual(set(groups), {('agent_runtime', 'hermes'), ('agent_runtime', 'pi'), ('model', 'model-a'),
                                       ('model', 'model-b'), ('workflow', 'develop')})
        self.assertEqual(groups['agent_runtime', 'hermes'], groups['model', 'model-a'])
        self.assertEqual(groups['agent_runtime', 'pi'].friction_codes, {'F7': 1})
        self.assertEqual(groups['workflow', 'develop'].completion_rate, 0.5)
        self.assertEqual(groups['workflow', 'develop'].friction_density, 4)
        self.assertNotIn('never_expose', repr(result))

    def test_missing_measurements_do_not_become_inferred_zeroes(self):
        empty = summarize_statistics([], []).overall
        self.assertEqual(empty.runs_observed, 0)
        self.assertEqual(empty.silent_false_run_count, 0)
        self.assertEqual(empty.friction_codes, {})
        self.assertIsNone(empty.completion_rate)
        self.assertIsNone(empty.friction_free_first_pass_rate)
        self.assertIsNone(empty.friction_density)
        self.assertIsNone(empty.waste_rate)
        self.assertIsNone(empty.human_wait_rate)
        measured = RunStatisticsInput('a', completed=True, friction_complete=True, wasted_turns=0, total_turns=3,
                                      human_wait_ms=0, total_run_ms=10)
        result = summarize_statistics([measured], []).overall
        self.assertEqual(result.friction_free_first_pass_rate, 1)
        self.assertEqual(result.friction_density, 0)
        self.assertEqual(result.waste_rate, 0)
        self.assertEqual(result.human_wait_rate, 0)
        partial = RunStatisticsInput('b', wasted_turns=0, human_wait_ms=0)
        result = summarize_statistics([measured, partial], []).overall
        self.assertIsNone(result.completion_rate)
        self.assertIsNone(result.friction_free_first_pass_rate)
        self.assertIsNone(result.friction_density)
        self.assertIsNone(result.waste_rate)
        self.assertIsNone(result.human_wait_rate)
        result = summarize_statistics([partial], [_event('b', kind='friction_detected', friction_code='F4')]).overall
        self.assertEqual(result.friction_free_first_pass_rate, 0)
        self.assertIsNone(result.friction_density)
        self.assertEqual(result.friction_codes, {'F4': 1})

    def test_reject_duplicate_runs_and_impossible_waste(self):
        run = RunStatisticsInput('a')
        with self.assertRaisesRegex(ValueError, 'exactly once'):
            summarize_statistics([run, run], [])
        with self.assertRaisesRegex(ValueError, 'nonnegative'):
            RunStatisticsInput('a', wasted_turns=-1)
        with self.assertRaisesRegex(ValueError, 'exceed'):
            RunStatisticsInput('a', human_wait_ms=2, total_run_ms=1)
