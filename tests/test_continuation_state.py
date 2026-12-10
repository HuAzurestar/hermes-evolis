"""Canonical Run state stays independent from live execution permission."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any
import unittest

from evolis.core.continuation_recovery import HOST_APPROVAL
from evolis.core.continuation_state import ExecutionObservation, StateReconciler
from evolis.core.work_budget import BUDGET_EVENT, BUDGET_PAUSE


class StateReconcilerTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 8, tzinfo=timezone.utc)
        self.binding = dict(binding_id='binding', session_id='session', session_key='test:terminal')
        self.snapshot: dict[str, Any] = dict(
            run_id='run', revision=1, definition=dict(id='workflow', tasks=[dict(id='work')]), task_states={'work': 'R'},
            decisions=[dict(kind='checkout', action='claim', task_name='work')],
            control=dict(binding=self.binding, execution_allowed=True, stop_revision=0,
                         claims={'work': dict(binding_id='binding', claim_id='claim')}))
        self.lease = ExecutionObservation('run', 1, 'binding', 'leased', 'lease', self.now + timedelta(seconds=10))
        self.scope = dict(task_name='work', claim_id='claim', binding_id='binding', stop_revision=0)

    def project(self, observation=None):
        state = StateReconciler.project(self.snapshot, observation, now=self.now)
        return state.state, state.reason

    def append(self, **row):
        self.snapshot['decisions'].append(row)
        self.snapshot['revision'] += 1
        self.lease = replace(self.lease, revision=self.snapshot['revision'])

    def test_requires_exact_unexpired_lease_not_a_binding_or_hook(self):
        self.assertEqual(self.project(), ('paused_ghost', 'no_execution_lease'))
        self.assertEqual(self.project(self.lease), ('active', 'execution_lease'))
        for observation in (replace(self.lease, revision=0), replace(self.lease, run_id='different'),
                            replace(self.lease, binding_id='old'), replace(self.lease, lease_id=None),
                            replace(self.lease, lease_id='unknown'), replace(self.lease, expires_at=self.now),
                            replace(self.lease, expires_at=datetime(2026, 12, 9)),
                            replace(self.lease, status='idle')):
            with self.subTest(observation=observation):
                self.assertEqual(self.project(observation), ('paused_ghost', 'no_execution_lease'))
        self.assertEqual(self.project(replace(self.lease, status='debug_paused')), ('paused_ghost', 'debug_paused'))
        self.assertEqual(self.project(replace(self.lease, status='degraded')), ('stale_degraded', 'host_degraded'))
        self.assertEqual(self.project(replace(self.lease, status='dead')), ('stale_degraded', 'host_dead'))
        self.assertEqual(self.project(replace(self.lease, status='approval_pending')),
                         ('needs_human', 'host_approval_pending'))
        self.snapshot['task_states']['work'] = 'P'
        self.snapshot['control']['claims'].clear()
        self.assertEqual(self.project(self.lease), ('paused_ghost', 'task_not_claimed'))

    def test_durable_state_beats_live_lease(self):
        self.snapshot['task_states']['work'] = 'B'
        self.assertEqual(self.project(self.lease), ('needs_human', 'blocked'))
        self.snapshot['task_states']['work'] = 'Q'
        self.snapshot['control']['await'] = {'operation_id': 'operation'}
        self.assertEqual(self.project(self.lease), ('stale_degraded', 'unverified_wait'))
        self.append(kind='await_operation', task_name='work', operation_id='operation', status='waiting')
        self.assertEqual(self.project(self.lease), ('awaiting', 'outstanding_operation'))
        self.append(kind='await_late', task_name='work', operation_id='operation', status='finished')
        self.assertEqual(self.project(self.lease), ('awaiting', 'outstanding_operation'))
        self.append(kind='await_operation', task_name='work', operation_id='operation', status='unknown')
        self.assertEqual(self.project(self.lease), ('stale_degraded', 'unverified_wait'))
        self.snapshot['control']['execution_allowed'] = False
        self.assertEqual(self.project(self.lease), ('paused_ghost', 'operator_paused'))
        for task_state, reason in (('F', 'failed'), ('S', 'completed')):
            self.snapshot['task_states']['work'] = task_state
            self.assertEqual(self.project(self.lease), ('terminal', reason))
        self.snapshot['control']['cancelled'] = {'source': 'test'}
        self.assertEqual(self.project(self.lease), ('terminal', 'cancelled'))

    def test_hard_budget_and_host_approval_are_scope_specific(self):
        self.append(**{**self.scope, 'binding_id': 'stale'}, kind='stalled_alert',
                    stalled_alert={'reason': HOST_APPROVAL})
        self.assertEqual(self.project(self.lease), ('active', 'execution_lease'))
        self.append(**self.scope, kind='stalled_alert', stalled_alert={'reason': HOST_APPROVAL})
        self.assertEqual(self.project(self.lease), ('needs_human', HOST_APPROVAL))
        self.append(**self.scope, kind='stalled_alert_cleared')
        self.append(**self.scope, kind=BUDGET_EVENT, severity='hard')
        self.assertEqual(self.project(self.lease), ('paused_ghost', BUDGET_PAUSE))
        self.snapshot['control']['stop_revision'] = 2
        self.assertEqual(self.project(), ('paused_ghost', 'no_execution_lease'))

    def test_stale_claim_and_ended_session_do_not_project_active(self):
        self.snapshot['control']['claims']['work']['binding_id'] = 'old'
        self.assertEqual(self.project(self.lease), ('stale_degraded', 'unverified_claim'))
        self.snapshot['control']['session_ended'] = {'local_wake': True}
        self.assertEqual(self.project(self.lease), ('stale_degraded', 'session_ended'))
