"""Run entry planning must not own or bypass session authority."""

from contextlib import contextmanager
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast
import unittest
from unittest.mock import Mock, patch

from evolis.core.session_binding import Caller, ControlDenied, SessionBinding
from evolis.core.session_entry import EntryPlan
from evolis.core.workflow import CapabilityRegistry
from evolis.core.workflow_registry import WorkflowHooks, WorkflowRegistry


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
            return EntryPlan('demo', summary, scope, selection, resolution, issue)

        def bind(plan):
            self.assertEqual(events, ['lock', 'plan'])
            events.append('bind')
            return replace(plan, summary='DEMO-1: fixture')

        hooks = WorkflowRegistry()
        hooks.register('demo', WorkflowHooks(entry_binding=bind))
        session = SessionBinding(self.root, entry_planner=plan, registry=hooks)

        def create(workflow, registry, *, control, execution_scope, workspace_selection, summary):
            self.assertEqual(events, ['lock', 'plan', 'bind'])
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
        self.assertEqual(events, ['lock', 'plan', 'bind', 'create', 'unlock'])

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

    def test_entry_hook_cannot_replace_the_resolved_workflow(self):
        hooks = WorkflowRegistry()
        entry_hook = Mock(return_value=EntryPlan('other', None))
        hooks.register('demo', WorkflowHooks(entry_binding=entry_hook))
        planner = Mock(return_value=EntryPlan('demo', None))
        session = SessionBinding(self.root, entry_planner=planner, registry=hooks)
        with self.assertRaisesRegex(ControlDenied, 'confirmed host session'):
            session.run(Caller('main', ''), self.entry, self.registry)
        entry_hook.assert_not_called()
        with self.assertRaisesRegex(ValueError, 'same workflow'):
            session.run(self.caller, self.entry, self.registry)
        entry_hook.assert_called_once_with(planner.return_value)
        self.assertEqual(list(session.store.list_runs()), [])

    def test_guide_hook_is_local_and_updates_version_without_mutating_the_run(self):
        (self.root / 'workflow').mkdir()
        (self.root / 'task').mkdir()
        (self.root / 'workflow' / 'demo.yaml').write_text(
            'schema: evolis.workflow/v1\nid: demo\ntasks:\n  - {id: a, uses: a, rely: []}\n', encoding='utf-8')
        (self.root / 'task' / 'a.yaml').write_text(
            'title: A\nguide: Frozen guide\ntools: []\nacceptance: []\n', encoding='utf-8')
        hooks = WorkflowRegistry()
        fragment = Mock(return_value='Workflow addition')
        hooks.register('demo', WorkflowHooks(guide_fragment=fragment))
        session = SessionBinding(self.root, registry=hooks)
        legacy = SessionBinding(self.root)

        created = session.run(self.caller, {'workflow_name': 'demo'}, self.registry)
        committed = session.store.read(created['run_id'])
        legacy_view = cast(list[dict[str, Any]], legacy.list(self.caller, 'workflow_run')['runs'])[0]
        fragment.assert_called_once_with(committed, legacy_view)
        self.assertEqual(legacy_view['guide'], 'Frozen guide')
        self.assertEqual(created['guide'], 'Frozen guide\n\nWorkflow addition')
        self.assertNotEqual(created['guide_version'], legacy_view['guide_version'])
        self.assertEqual(session.list(self.caller, 'workflow_run')['runs'], [created])
        self.assertEqual(session.run(self.caller, {'run_id': created['run_id']}, self.registry), created)
        context = session.guide_context(self.caller)
        assert context is not None
        self.assertEqual(json.loads(context), {'revision': 0, **created})
        fragment.reset_mock(return_value=True)
        fragment.return_value = None
        self.assertIsNone(session.guide_context(Caller('other', self.caller.session_key)))
        fragment.assert_not_called()
        self.assertEqual(session.list(self.caller, 'workflow_run')['runs'], [legacy_view])
        self.assertEqual(session.store.read(created['run_id']), committed)
