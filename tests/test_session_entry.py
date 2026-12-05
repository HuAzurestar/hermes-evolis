"""Run entry planning must not own or bypass session authority."""

from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from evolis.core.session_binding import Caller, ControlDenied, SessionBinding
from evolis.core.session_entry import EntryPlan
from evolis.core.workflow import CapabilityRegistry


class EntryPlannerBoundaryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.registry = CapabilityRegistry({}, {})
        self.caller = Caller('main', 'agent:fixture:local:dm:chat')
        self.entry = {'issue_url': 'https://fixture.example/issues/DEMO-1'}
        self.expected = {'issue_id': 'confirmed-issue'}

    def test_planner_receives_confirmed_issue_inside_lock_but_never_grants_control(self):
        issue = {'issue_id': 'confirmed-issue'}
        scope = {'issue': issue, 'repository': 'example/fixture'}
        resolution = {'repository': 'example/fixture', 'source': 'explicit'}
        selection = object()
        events = []

        @contextmanager
        def lock():
            events.append('lock')
            yield
            events.append('unlock')

        def plan(args, summary, *, expected_issue):
            self.assertEqual(events, ['lock'])
            self.assertEqual(args, self.entry)
            self.assertIsNone(summary)
            self.assertIs(expected_issue, self.expected)
            events.append('plan')
            return EntryPlan('demo', 'DEMO-1: fixture', scope, selection, resolution, issue)

        session = SessionBinding(self.root, entry_planner=plan)

        def create(workflow, registry, *, control, execution_scope, workspace_selection, summary):
            self.assertEqual(events, ['lock', 'plan'])
            self.assertEqual(workflow, 'demo')
            self.assertIs(registry, self.registry)
            self.assertIs(execution_scope, scope)
            self.assertIs(workspace_selection, selection)
            self.assertEqual(summary, 'DEMO-1: fixture')
            binding = control['binding']
            self.assertEqual((binding['session_id'], binding['session_key']),
                             (self.caller.session_id, self.caller.session_key))
            self.assertEqual(control['human_issue_entry'], {'binding_id': binding['binding_id'],
                                                             'ref': self.entry['issue_url']})
            self.assertIs(control['development_issue'], issue)
            self.assertEqual(control['claims'], {})
            self.assertTrue(control['execution_allowed'])
            events.append('create')
            return {'run_id': 'new'}

        with (patch.object(session.store, 'binding_lock', lock),
              patch.object(session.store, 'create', side_effect=create),
              patch('evolis.core.session_binding._view', return_value={'run_id': 'new'})):
            result = session.run(self.caller, self.entry, self.registry,
                                 expected_issue=self.expected, human_issue=True)
        self.assertEqual(result, {'run_id': 'new', 'summary': 'DEMO-1: fixture',
                                  'repository_resolution': resolution})
        self.assertEqual(events, ['lock', 'plan', 'create', 'unlock'])

    def test_rejected_controller_or_policy_does_not_create_run(self):
        planner = Mock(side_effect=ValueError('rejected policy'))
        session = SessionBinding(self.root, entry_planner=planner)
        with patch.object(session.store, 'create') as create:
            with self.assertRaisesRegex(ControlDenied, 'host-confirmed issue reference'):
                session.run(self.caller, {**self.entry, 'workflow_name': 'evolis-release-promote'}, self.registry)
            with self.assertRaisesRegex(ControlDenied, 'confirmed host session'):
                session.run(Caller('main', ''), self.entry, self.registry)
            planner.assert_not_called()
            with self.assertRaisesRegex(ValueError, 'rejected policy'):
                session.run(self.caller, self.entry, self.registry)
            planner.assert_called_once()
            create.assert_not_called()
