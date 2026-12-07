"""Zero-CI projection from native preflight and independent automation budget."""

from unittest import TestCase

from evolis.connectors.git.workspace import WorkspaceError
from evolis.core.ci_blocker import current_ci_blocker
from evolis.core.continuation_budget import continuation_budget_exhausted
from evolis.surfaces.dashboard.dashboard_clarify import pending_clarify
from evolis.surfaces.dashboard.dashboard_runs import RunViews
from evolis.surfaces.dashboard_api import reads
from evolis.workflows.development.release_ci import ReleaseCINotPassing, ReleaseCINotTriggered, read_release_ci


def check_blocked_approval(case, result, draft_ci, operations):
    """Exercise the real Task dispatcher, committed Run reader, and Dashboards."""
    store = case.binding.store
    snapshot = store.read(case.run_id)
    case.assertIsNone(pending_clarify(snapshot))
    case.assertEqual(snapshot['task_states']['acceptance'], 'R')
    case.assertEqual(snapshot['decisions'][-1]['status'], 'error')
    case.assertEqual([name for name, _ in operations], ['draft', 'draft', 'close'])
    views = RunViews(case.profile, profile='dev')
    detail = reads.get_run(views, case.run_id, {})
    if draft_ci is None:
        case.assertEqual((result['error_kind'], result['state'], result['ready']),
                         ('ci_not_triggered', 'ci_not_triggered', False))
        case.assertEqual((detail.activity, detail.wait_cause), ('stalled', 'ci_not_triggered'))
        case.assertIsNone(detail.pending_interaction)
        case.assertEqual(reads.list_runs(views, {'status': 'active'}).items, [])
        case.assertIn(b'Release CI did not start', views.render('/runs/' + case.run_id))
    else:
        case.assertIn('passing Release CI', result['error'])
        case.assertEqual((detail.activity, detail.wait_cause), ('active', None))


class CIObservationTests(TestCase):
    def test_empty_is_not_inferred_from_unrelated_or_malformed_data(self):
        facts = {'policy': {'repository': 'org/repo', 'base_branch': 'release-target'},
                 'pr_number': 10, 'head_sha': 'a' * 40, 'base_sha': 'b' * 40}
        with self.assertRaises(ReleaseCINotTriggered):
            read_release_ci(lambda _: {'workflow_runs': [], 'total_count': 0}, facts, require_triggered=True)
        for reply in ({'workflow_runs': [], 'total_count': 1}, {'workflow_runs': [{}]}):
            with self.subTest(reply=reply):
                self.assertEqual(read_release_ci(lambda _, reply=reply: reply, facts, require_triggered=True), {})
        with self.assertRaisesRegex(WorkspaceError, 'GitHub did not return') as result:
            read_release_ci(lambda _: {'workflow_runs': None}, facts, require_triggered=True)
        self.assertNotIsInstance(result.exception, ReleaseCINotPassing)

    def test_old_or_late_outcome_cannot_stall_current_claim(self):
        scope = dict(task_name='acceptance', binding_id='controller', claim_id='claim', stop_revision=5)
        receipt = dict(kind='task_tool_finished', error_kind='ci_not_triggered',
                       tool_name='evolis_development_handoff', **scope)
        verdict = {'definition': {'id': 'evolis-development'}, 'task_states': {'acceptance': 'R'},
                   'control': {'binding': {'binding_id': 'controller'},
                               'claims': {'acceptance': {'claim_id': 'claim'}}, 'stop_revision': 5}}
        for stale in (dict(stop_revision=4), dict(claim_id='old'), dict(binding_id='old'), dict(late_after_stop=True)):
            with self.subTest(stale=stale):
                self.assertIsNone(current_ci_blocker({**verdict, 'decisions': [receipt | stale]}, 'acceptance'))
        unknown = receipt | {'error_kind': 'transient_network_error'}
        self.assertEqual(current_ci_blocker({**verdict, 'decisions': [receipt, unknown]}, 'acceptance'),
                         'ci_not_triggered')


class ContinuationBudgetTests(TestCase):
    def test_cap_counts_reservations_once_despite_progress_and_scopes(self):
        scope = dict(task_name='landing', binding_id='owner', claim_id='claim', stop_revision=2)
        first = dict(kind='continuation_offer', candidate={**scope, 'progress': 'old'}, delivery_id='first')
        second = dict(kind='continuation_offer', candidate={**scope, 'progress': 'new'}, delivery_id='second')
        records = [first, first, {'kind': 'stalled_alert'}, {'kind': 'delivery_rejected', 'delivery_id': 'first'}]
        self.assertFalse(continuation_budget_exhausted(records, scope, limit=2))
        records.append(second)
        self.assertTrue(continuation_budget_exhausted(records, {**scope, 'action': 'checkout'}, limit=2))
        for new_scope in (dict(task_name='report'), dict(binding_id='other'), dict(claim_id='other'),
                          dict(stop_revision=3)):
            with self.subTest(new_scope=new_scope):
                self.assertFalse(continuation_budget_exhausted(records, scope | new_scope, limit=2))
        self.assertTrue(continuation_budget_exhausted([], scope, limit=0))
        with self.assertRaises(ValueError):
            continuation_budget_exhausted([], scope, limit=-1)
