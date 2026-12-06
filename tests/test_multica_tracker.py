"""Contract tests for reading Multica through the frozen TrackerPort."""

import json
import subprocess
import unittest
from unittest.mock import patch
from uuid import UUID

from evolis.connectors.git.workspace import WorkspaceError
from evolis.connectors.multica.multica_integration import MulticaReadFailure
from evolis.connectors.multica.multica_tracker import MulticaTracker
from evolis.ports.tracker import ProjectRepository, TrackerPort, WorkItem


class MulticaTrackerTests(unittest.TestCase):
    workspace, child, parent, project, blocker = (str(UUID(int=n)) for n in range(1, 6))
    command = ['multica', '--profile', 'named', '--server-url', 'https://multica.example/instance']

    def setUp(self):
        self.tracker: TrackerPort = MulticaTracker(self.command, {}, self.workspace)
        self.calls = []
        self.responses = {}
        transport = patch('evolis.connectors.multica.multica_integration.subprocess.run', side_effect=self.cli)
        transport.start()
        self.addCleanup(transport.stop)

    def cli(self, command, **_kwargs):
        prefix = [*self.command, '--workspace-id', self.workspace]
        self.assertEqual(command[:len(prefix)], prefix)
        self.assertEqual(command[-2:], ['--output', 'json'])
        args = tuple(command[len(prefix):-2])
        self.calls.append(args)
        response = self.responses[args]
        if isinstance(response, int):
            raise subprocess.CalledProcessError(response, command)
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(response).encode())

    def test_child_projection_inherits_only_project_and_keeps_all_repository_facts(self):
        self.responses[('issue', 'get', 'TEST-1')] = {'issue': {
            'workspace_id': self.workspace, 'id': self.child, 'identifier': 'TEST-1', 'title': 'Child',
            'status': 'todo', 'project_id': None, 'parent_issue_id': self.parent,
            'labels': [{'name': 'feature'}, 'feature', 'urgent', {'name': 7}],
            'blocked_by': [{'id': self.blocker}, {'id': self.blocker}, {'id': 'invalid'}],
        }}
        self.responses[('issue', 'get', self.parent)] = {
            'workspace_id': self.workspace, 'id': self.parent, 'identifier': 'TEST-2', 'title': 'Parent',
            'status': 'done', 'project_id': self.project, 'labels': ['parent'],
        }
        resources = ('project', 'resource', 'list', self.project)
        urls = ('https://github.com/Org/One.git', 'https://github.com/org/one',
                'https://github.com/Org/Two', 'https://github.com/Org/One/tree/main')
        self.responses[resources] = {'resources': [
            {'workspace_id': self.workspace, 'project_id': self.project, 'resource_type': 'github_repo',
             'resource_ref': {'url': url, 'ref': 'main'}} for url in urls
        ]}
        expected = (ProjectRepository('Org/One', urls[0]), ProjectRepository('Org/Two', urls[2]))
        self.assertEqual(self.tracker.get_work_item('TEST-1'), WorkItem(
            self.child, 'Child', 'todo', project_id=self.project, project_repos=expected,
            parent=self.parent, labels=('feature', 'urgent'), depends_on=(self.blocker,),
        ))
        self.assertEqual(self.tracker.list_project_repositories(self.project), expected)
        self.assertEqual(self.calls, [('issue', 'get', 'TEST-1'), ('issue', 'get', self.parent), resources, resources])

    def test_only_not_found_is_an_absent_item_and_invalid_selectors_do_not_reach_cli(self):
        issue = ('issue', 'get', self.child)
        self.responses[issue] = 4
        self.assertIsNone(self.tracker.get_work_item(self.child))
        self.responses[issue] = 7
        with self.assertRaises(MulticaReadFailure) as error:
            self.tracker.get_work_item(self.child)
        self.assertEqual(error.exception.facts, {'kind': 'cli_exit', 'exit_code': 7})
        with self.assertRaises(WorkspaceError):
            self.tracker.get_work_item('--help')
        with self.assertRaises(WorkspaceError):
            self.tracker.list_project_repositories('--help')
        self.assertEqual(self.calls, [issue, issue])
