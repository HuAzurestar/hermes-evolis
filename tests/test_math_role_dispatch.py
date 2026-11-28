import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from evolis.builtin_math_paper import ROLE_ORDER, preflight
from evolis.github_delivery import _MulticaCommand
from evolis.math_role_dispatch import dispatch, verify_completed
from evolis.multica_intake import BIND
from evolis.workspace import WorkspaceError


def uid(n):
    return f'00000000-0000-4000-8000-{n:012d}'


class MathRoleDispatchTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cwd = self.root / 'checkout'
        self.cwd.mkdir()
        git = ['git', '-C', str(self.cwd)]
        subprocess.run([*git, 'init', '-q'], check=True)
        subprocess.run([*git, 'remote', 'add', 'origin', 'https://github.com/Owner/Paper.git'], check=True)
        (self.root / 'evolis').mkdir()
        self.bound = {'workspace_id': uid(1), 'issue_id': uid(2), 'project_id': uid(3), 'repository': 'Owner/Paper'}
        self.roles = {role: {'agent_id': uid(n)} for n, role in enumerate(ROLE_ORDER, 4)}
        self.config('multica-roles', {'multica_workspace_id': uid(1), 'roles': self.roles})
        self.scope = {'workspace_id': uid(1), 'workspace_slug': 'papers', 'project_id': uid(3), 'repository': 'owner/paper'}
        self.config('multica', {'server_url': 'https://multica.example/service', 'cli_profile': 'papers', 'scopes': [self.scope]})
        self.command = ['multica', '--profile', 'papers', '--server-url', 'https://multica.example/service', '--workspace-id', uid(1)]
        self.snapshot = {'run_id': 'a' * 32, 'definition': {'id': 'math-paper'}, 'decisions': [
            {'kind': 'task_tool_finished', 'tool_name': BIND, 'status': 'ok', 'multica_binding': self.bound}]}
        self.plan = preflight(self.root, self.snapshot, {'repository': 'owner/paper', 'lean_dir': '.', 'tex_entry': 'main.tex'})
        self.parent = {'id': uid(2), 'workspace_id': uid(1), 'project_id': uid(3), 'status': 'in_progress'}
        self.workspace = {'id': uid(1), 'slug': 'papers'}
        self.children = []
        self.runs = []
        self.agent_rows = {uid(i): {'id': uid(i), 'workspace_id': uid(1), 'archived_at': None} for i in range(4, 7)}
        self.events = []
        self.create_error = False
        self.children_total = None
        self.authorize = Mock(side_effect=self.reserve)

        # issue get goes through the shared delivery reader.
        get = patch('evolis.github_delivery._cli', side_effect=self.cli)
        get.start()
        self.addCleanup(get.stop)

    def config(self, name, value):
        (self.root / 'evolis' / f'{name}.json').write_text(json.dumps(value), encoding='utf-8')

    def reserve(self, *, reserve, write_key):
        self.assertIs(reserve, True)
        self.events.append('reserve')
        self.assertFalse(any(row.get('write_key') == write_key for row in self.snapshot['decisions']))
        self.snapshot['decisions'].append({'kind': 'delivery_write_intent', 'write_key': write_key})

    def cli(self, command, label, cwd, data=None, child_env=None):
        self.assertEqual(child_env, getattr(self, 'expected_env', None))
        self.assertEqual(cwd, self.cwd)
        self.assertEqual(command[:len(self.command)], self.command)
        self.assertEqual(command[-2:] if '--project' not in command else command[-4:-2], ['--output', 'json'])
        category, verb, *args = command[len(self.command):]
        self.events.append(f'{category} {verb}')
        if category == 'workspace':
            self.assertEqual((verb, args[0]), ('get', uid(1)))
            return self.workspace
        if category == 'agent':
            self.assertEqual(verb, 'get')
            return self.agent_rows[args[0]]
        self.assertEqual(category, 'issue')
        if verb == 'get':
            if args[0] == uid(2):
                return self.parent
            return {'issue': next(row for row in self.children if row['id'] == args[0])}
        if verb == 'children':
            self.assertEqual(args[0], uid(2))
            staged = []
            for stage in sorted({row['stage'] for row in self.children if row['stage'] is not None}):
                issues = [row for row in self.children if row['stage'] == stage]
                staged.append({'stage': stage, 'total': len(issues), 'issues': issues})
            return {'total': len(self.children) if self.children_total is None else self.children_total,
                    'stages': staged, 'unstaged': [row for row in self.children if row['stage'] is None]}
        if verb == 'create':
            self.assertEqual(self.events[-2], 'reserve')
            self.assertNotIn('--allow-duplicate', args)
            self.assertNotIn('--assignee', args)
            self.assertIn('--description-stdin', args)

            def value(flag):
                return args[args.index(flag) + 1]

            child = {'id': uid(100 + len(self.children)), 'identifier': f'PAPER-{100 + len(self.children)}',
                     'workspace_id': uid(1), 'project_id': value('--project') if '--project' in args else None,
                     'parent_issue_id': value('--parent'), 'stage': int(value('--stage')), 'assignee_type': 'agent',
                     'assignee_id': value('--assignee-id'), 'title': value('--title'), 'description': data,
                     'status': value('--status')}
            self.assertEqual(child['status'], 'in_progress')
            self.children.append(child)
            if self.create_error:
                raise WorkspaceError('timeout after creation')
            return {'id': child['id']}
        if verb == 'runs':
            self.assertIn(args[0], [r['id'] for r in self.children])
            return self.runs
        self.fail(f'Unexpected command: {verb}')

    def dispatch(self, role='lean', number=1, handoff='Accepted paper brief', plan=None):
        return dispatch(self.root, self.snapshot, self.cwd, plan or self.plan, role, number, handoff, self.authorize)

    def complete(self, receipt):
        return verify_completed(self.root, self.snapshot, self.cwd, self.plan, 'lean', 1, 'Accepted paper brief', receipt)

    def test_named_run_uses_frozen_roles_and_scoped_cli_environment(self):
        self.bound['connection'] = 'fixture'
        self.snapshot['execution_scope'] = {'issue': {**self.bound, 'roles': self.roles}}
        (self.root / 'evolis' / 'multica-roles.json').unlink()
        (self.root / 'evolis' / 'multica.json').unlink()
        self.expected_env = {'MULTICA_TOKEN': 'synthetic-fixture'}
        routed = _MulticaCommand([*self.command, 'issue', 'comment'], self.expected_env)
        with patch('evolis.math_role_dispatch._context', return_value=(self.bound, routed)):
            result = dispatch(self.root, self.snapshot, self.cwd, self.plan, 'lean', 1, 'Start', self.authorize)
        self.assertEqual(result['agent_id'], uid(4))
        self.assertNotIn('synthetic-fixture', json.dumps(result))

    def test_one_scoped_child_with_reserved_round_and_exact_readback(self):
        receipt = self.dispatch('writer', 2, 'Use head. @other [ping](mention://agent/id)')
        self.assertEqual(self.events, ['issue get', 'workspace get', 'issue children', 'agent get', 'agent get', 'agent get',
                                       'reserve', 'issue create', 'issue get'])
        self.authorize.assert_called_once_with(reserve=True, write_key='math-role:2:writer')
        self.assertEqual(receipt, {'workspace_id': uid(1), 'parent_issue_id': uid(2), 'project_id': uid(3),
                                  'child_issue_id': uid(100), 'child_identifier': 'PAPER-100',
                                  'child_issue_path': '/service/papers/issues/PAPER-100', 'role': 'writer',
                                  'agent_id': uid(5), 'round_number': 2, 'stage': 5, 'write_key': 'math-role:2:writer'})
        self.assertIn('Edit only the paper', self.children[0]['description'])
        self.assertNotIn('mention:', self.children[0]['description'])
        self.assertNotIn('@other', self.children[0]['description'])

    def test_timeout_after_creation_recovers_read_only(self):
        self.create_error = True
        with self.assertRaisesRegex(WorkspaceError, 'timeout'):
            self.dispatch()
        self.events.clear()
        self.assertEqual(self.dispatch()['child_issue_id'], uid(100))
        self.assertEqual(self.events, ['issue get', 'workspace get', 'issue children', 'issue get'])
        self.authorize.assert_called_once()
        self.events.clear()
        with self.assertRaisesRegex(WorkspaceError, 'original staged dispatch'):
            self.dispatch(handoff='Changed brief')
        self.assertNotIn('issue create', self.events)

    def test_missing_child_after_reservation_never_creates_or_relaunches(self):
        self.reserve(reserve=True, write_key='math-role:1:lean')
        with self.assertRaisesRegex(WorkspaceError, 'unconfirmed'):
            self.dispatch()
        self.assertNotIn('issue create', self.events)
        self.authorize.assert_not_called()

    def test_unreserved_and_ambiguous_children_fail_closed(self):
        self.dispatch()
        self.snapshot['decisions'].pop()
        with self.assertRaisesRegex(WorkspaceError, 'Unreserved'):
            self.dispatch()
        self.reserve(reserve=True, write_key='math-role:1:lean')
        self.children.append({**self.children[0], 'id': uid(101), 'title': 'Other child'})
        with self.assertRaisesRegex(WorkspaceError, 'Ambiguous'):
            self.dispatch()
        self.authorize.assert_called_once()

    def test_incomplete_discovery_stops_even_on_empty_page(self):
        self.children_total = 1
        with self.assertRaisesRegex(WorkspaceError, 'Incomplete'):
            self.dispatch()
        self.authorize.assert_not_called()

    def test_live_scope_and_agent_mismatch_fail_before_reservation(self):
        self.parent['project_id'] = uid(88)
        with self.assertRaisesRegex(WorkspaceError, 'identity changed'):
            self.dispatch()
        self.parent['project_id'] = uid(3)
        self.workspace['slug'] = 'other'
        with self.assertRaisesRegex(WorkspaceError, 'workspace identity changed'):
            self.dispatch()
        self.workspace['slug'] = 'papers'
        self.agent_rows[uid(6)]['workspace_id'] = uid(88)
        with self.assertRaisesRegex(WorkspaceError, 'active Agent'):
            self.dispatch()
        self.authorize.assert_not_called()

    def test_denied_reservation_never_sends_a_create(self):
        self.authorize.side_effect = WorkspaceError('reservation denied')
        with self.assertRaisesRegex(WorkspaceError, 'reservation denied'):
            self.dispatch()
        self.assertNotIn('issue create', self.events)

    def test_tampered_plan_or_invalid_round_fails_without_remote_calls(self):
        with self.assertRaisesRegex(WorkspaceError, 'does not|no longer'):
            self.dispatch(plan={**self.plan, 'issue_id': uid(91)})
        with self.assertRaisesRegex(WorkspaceError, 'positive revision round'):
            self.dispatch(number=True)
        self.assertEqual(self.events, [])

    def test_child_field_mismatch_fails_exact_readback(self):
        self.dispatch()
        for field, mismatch in [('assignee_type', 'member'), ('assignee_id', uid(5)), ('project_id', None),
                                ('stage', 2), ('workspace_id', uid(33)), ('description', 'edited')]:
            with self.subTest(field=field):
                original = self.children[0][field]
                self.children[0][field] = mismatch
                with self.assertRaises(WorkspaceError):
                    self.dispatch()
                self.children[0][field] = original
        self.authorize.assert_called_once()

    def test_completion_only_accepts_the_exact_done_child_and_one_completed_direct_run(self):
        receipt = self.dispatch()
        self.events.clear()
        with self.assertRaisesRegex(WorkspaceError, 'not done'):
            self.complete(receipt)
        self.children[0]['status'] = 'done'
        self.runs = [{'kind': 'direct', 'status': 'completed', 'id': uid(101), 'runtime_id': uid(102),
                      'agent_id': uid(4), 'workspace_id': uid(1), 'issue_id': uid(100)}]
        with self.assertRaisesRegex(WorkspaceError, 'original dispatched child'):
            self.complete({**receipt, 'child_issue_id': uid(99)})
        self.assertEqual(self.complete(receipt), {**receipt, 'role_run_id': uid(101), 'runtime_id': uid(102)})
        for field, mismatch in [('agent_id', uid(5)), ('status', 'failed'), ('issue_id', uid(99)),
                                ('trigger_comment_id', uid(78)), ('workspace_id', uid(90))]:
            with self.subTest(field=field):
                original = self.runs[0]
                self.runs[0] = {**original, field: mismatch}
                with self.assertRaisesRegex(WorkspaceError, 'original direct run'):
                    self.complete(receipt)
                self.runs[0] = original
        self.runs.append({**self.runs[0], 'id': uid(103)})
        with self.assertRaisesRegex(WorkspaceError, 'unambiguous'):
            self.complete(receipt)
        self.assertNotIn('reserve', self.events)
        self.assertNotIn('issue create', self.events)
