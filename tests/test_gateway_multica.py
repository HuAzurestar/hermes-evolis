"""Multica transport recovery, including a real subprocess and Dashboard listener."""

import json
import os
import sqlite3
import subprocess
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import UUID

import test_dashboard_discovery as dashboard

from evolis.connectors.github import github_delivery as github
from evolis.connectors.multica import multica_intake, multica_integration
from evolis.connectors.multica.runtime_observer import MulticaRuntimeObserver
from evolis.gateway.history import get_operation, list_operations
from evolis.gateway.multica import Delivery, Endpoint, Failure, exchange
from evolis.gateway.multica_ledger import JOURNAL
from evolis.gateway.multica_observer import observe
from evolis.workflows.development import builtin_collaboration as collaboration
from evolis.workflows.math_paper import math_workflow

WS, ISSUE, REF, AGENT, RUNTIME = (str(UUID(int=n)) for n in range(1, 6))
PRIVATE_MARKER = 'private-content-never-in-history'
PATH = '/api/v1/profiles/evolis/gateway/operations'


def check(ok):
    if not ok:
        raise AssertionError('Multica transport invariant failed')


def equal(actual, expected):
    if actual != expected:
        raise AssertionError(f'Expected {expected!r}, got {actual!r}')


@contextmanager
def fails(error, reason=None):
    try:
        yield
    except error as exc:
        if reason:
            check(reason in str(exc))
    else:
        raise AssertionError(f'Expected {error.__name__}')


def route(root, generation='a'):
    return [Endpoint('multica', root, generation), '--workspace-id', WS, 'issue']


def history(root):
    return list_operations(root, 'evolis', 1, 'multica').items


def receipts(root, key):
    detail = get_operation(root, 'evolis', 1, 'multica', key)
    if detail is None:
        raise AssertionError('Missing operation')
    return [step.receipt for step in detail.steps]


class OutboxTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.argv = [*route(self.root), 'comment', 'add', ISSUE, '--content-stdin', '--output', 'json']
        self.row = dict(id=REF, issue_id=ISSUE, parent_id=None, workspace_id=WS, content=PRIVATE_MARKER)

    def send(self, invoke):
        return exchange(self.argv, invoke, data=PRIVATE_MARKER, cwd=self.root / ('a' * 32))

    def read(self, rows, *, endpoint='a', thread: str | None = REF):
        flags = ['--thread', thread] if thread else ['--roots-only']
        argv = [*route(self.root, endpoint), 'comment', 'list', ISSUE, *flags, '--full', '--output', 'json']
        return exchange(argv, lambda: rows)

    def test_crash_after_commit_reconstruct_and_reconcile_only_exact_receipt(self):
        def interrupted():
            (pending,) = history(self.root)
            equal(pending.status, '结果未知 · 待回读')
            equal(pending.run_id, 'a' * 32)
            equal(receipts(self.root, pending.operation_id), ['SUBMIT_INTENT'])
            raise SystemExit

        with fails(SystemExit):
            self.send(interrupted)
        key = history(self.root)[0].operation_id
        blocked = Mock()
        with fails(ValueError, 'No repeat'):
            exchange([*route(self.root), *self.argv[4:]], blocked, data=PRIVATE_MARKER)
        blocked.assert_not_called()
        self.read([self.row], endpoint='b')
        self.read([self.row], thread=AGENT)
        self.read([self.row, dict(self.row, id=AGENT)], thread=None)
        for change in (dict(workspace_id=AGENT), dict(issue_id=AGENT), dict(content='changed'),
                       dict(parent_id=AGENT), dict(content_truncated=True), dict(id='invalid')):
            self.read([dict(self.row, **change)])
        equal(receipts(self.root, key), ['SUBMIT_INTENT'])
        self.read([self.row], thread=None)
        self.read([self.row])
        equal(receipts(self.root, key), ['SUBMIT_INTENT', 'RECONCILED'])
        with fails(ValueError):
            self.send(blocked)
        blocked.assert_not_called()
        check(PRIVATE_MARKER.encode() not in (self.root / JOURNAL).read_bytes())

    def test_concurrent_reservations_and_mismatched_ack(self):
        invoke = Mock(return_value={'id': AGENT})

        def submit(_):
            try:
                return self.send(invoke)
            except ValueError:
                return None

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(submit, range(8)))
        equal([value for value in results if value], [{'id': AGENT}])
        invoke.assert_called_once()
        key = history(self.root)[0].operation_id
        self.read([self.row])
        equal(receipts(self.root, key), ['SUBMIT_INTENT', 'ACKNOWLEDGED'])
        self.read([dict(self.row, id=AGENT)], thread=AGENT)
        equal(receipts(self.root, key), ['SUBMIT_INTENT', 'ACKNOWLEDGED', 'RECONCILED'])

    def test_late_timeout_cannot_regress_readback(self):
        def race():
            self.read([self.row])
            raise subprocess.TimeoutExpired(['multica'], 1)

        with fails(subprocess.TimeoutExpired):
            self.send(race)
        (op,) = [item for item in history(self.root) if item.run_id]
        equal((op.status, op.reason), ('已回读对账', None))
        equal(receipts(self.root, op.operation_id), ['SUBMIT_INTENT', 'RECONCILED'])

    def test_missing_id_and_transport_failure_are_not_acknowledgements(self):
        self.send(lambda: {})
        (op,) = history(self.root)
        equal(op.reason, 'missing_receipt')
        self.read([self.row])
        equal(receipts(self.root, op.operation_id), ['SUBMIT_INTENT', None, 'RECONCILED'])
        with patch('evolis.gateway.multica.subprocess.run', side_effect=OSError(PRIVATE_MARKER)), fails(OSError):
            Delivery([*route(self.root), 'runs', ISSUE]).execute(None, {}, None)
        equal(history(self.root)[0].reason, 'spawn_error')
        check(PRIVATE_MARKER.encode() not in (self.root / JOURNAL).read_bytes())

    def test_child_recovery_requires_original_body_route_and_assignee(self):
        prefix = route(self.root)
        cmd = [*prefix, 'create', '--parent', ISSUE, '--title', 'stage', '--assignee-id', AGENT]
        with fails(subprocess.TimeoutExpired):
            exchange(cmd, Mock(side_effect=subprocess.TimeoutExpired(cmd, 1)), data=PRIVATE_MARKER)
        key = history(self.root)[0].operation_id
        child = dict(id=REF, workspace_id=WS, title='stage', parent_issue_id=ISSUE,
                     assignee_type='agent', assignee_id=AGENT, description=PRIVATE_MARKER)
        get = [*prefix, 'get', REF]
        exchange(get, lambda: dict(child, assignee_id=RUNTIME))
        exchange(get, lambda: dict(child, description='wrong'))
        equal(receipts(self.root, key), ['SUBMIT_INTENT', None])
        exchange(get, lambda: {'issue': child})
        equal(receipts(self.root, key), ['SUBMIT_INTENT', None, 'RECONCILED'])

    def test_fail_closed_and_read_only_isolation(self):
        equal(history(self.root), [])
        check(not (self.root / JOURNAL).exists())
        target = self.root / JOURNAL
        target.parent.mkdir(parents=True)
        target.write_bytes(b'invalid database')
        invoke = Mock()
        with fails(Failure, 'ledger_unavailable'):
            self.send(invoke)
        invoke.assert_not_called()
        check(list_operations(self.root, 'evolis', 1, 'multica').partial)
        equal(target.read_bytes(), b'invalid database')

    def test_projection_never_echoes_untrusted_codes(self):
        self.send(lambda: {'id': REF})
        path = self.root / JOURNAL
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('UPDATE events SET reason=?', (PRIVATE_MARKER,))
        before = (path.read_bytes(), path.stat().st_mtime_ns)
        (op,) = history(self.root)
        check(op.reason is None)
        detail = get_operation(self.root, 'evolis', 1, None, op.operation_id)
        check(PRIVATE_MARKER not in str(detail))
        equal(list_operations(self.root, 'evolis', 1, 'gateway').items, [])
        equal(history(self.root / 'other'), [])
        equal(before, (path.read_bytes(), path.stat().st_mtime_ns))

    def test_unscoped_write_cannot_skip_the_journal(self):
        invoke = Mock()
        with fails(Failure, 'profile_required'):
            exchange(['multica', *self.argv[1:]], invoke, data=PRIVATE_MARKER)
        invoke.assert_not_called()

    def test_nested_worktree_update_keys_and_reads_are_run_local(self):
        prefix = route(self.root)
        post = [*prefix, 'update', ISSUE, '--status', 'in_review']
        get = [*prefix, 'get', ISSUE]
        row = dict(workspace_id=WS, id=ISSUE, status='in_review')
        first, second = (self.root / (letter * 32) / 'shared-repo' for letter in 'ab')
        with fails(subprocess.TimeoutExpired):
            exchange(post, Mock(side_effect=subprocess.TimeoutExpired(post, 1)), cwd=first)
        key = history(self.root)[0].operation_id
        exchange(post, lambda: row, cwd=second)
        exchange(get, lambda: row, cwd=second)
        equal(receipts(self.root, key), ['SUBMIT_INTENT', None])
        exchange(get, lambda: row, cwd=first)
        equal(receipts(self.root, key), ['SUBMIT_INTENT', None, 'RECONCILED'])
        equal(sorted(op.run_id or '' for op in history(self.root)), sorted([first.parent.name, second.parent.name] * 2))
        with fails(ValueError, 'No repeat'):
            exchange(post, lambda: row, cwd=first)

    def test_retirement_requires_explicit_detachment_and_cleared_stage(self):
        prefix = route(self.root)
        post = [*prefix, 'update', REF, '--status', 'cancelled', '--parent=']
        cwd = self.root / ('a' * 32)
        row = dict(workspace_id=WS, id=REF, status='cancelled')
        exchange(post, lambda: row, cwd=cwd)
        key = history(self.root)[0].operation_id
        get = [*prefix, 'get', REF]
        for extra in ({}, dict(parent_issue_id=ISSUE, stage=None), dict(parent_issue_id=None, stage=1),
                      dict(parent_issue_id=None), dict(stage=None)):
            exchange(get, Mock(return_value=dict(row, **extra)), cwd=cwd)
            equal(receipts(self.root, key), ['SUBMIT_INTENT', 'ACKNOWLEDGED'])
        exchange(get, lambda: dict(row, parent_issue_id=None, stage=None), cwd=cwd)
        equal(receipts(self.root, key), ['SUBMIT_INTENT', 'ACKNOWLEDGED', 'RECONCILED'])

    def test_paper_parent_review_uses_committed_round_not_repeated_reads(self):
        scope = dict(workspace_id=WS, project_id=None, repository='Org/Repo')
        config = self.root / 'evolis' / 'multica.json'
        config.parent.mkdir()
        config.write_text(json.dumps(dict(server_url='https://multica.invalid', scopes=[scope])))
        issue = dict(scope, issue_id=ISSUE)
        decisions = [dict(kind='task_tool_finished', tool_name=multica_intake.BIND, status='ok', multica_binding=issue)]
        snapshot: dict = dict(run_id='a' * 32, definition={'id': 'math-paper'}, decisions=decisions)
        cwd = self.root / snapshot['run_id']
        row = dict(id=ISSUE, workspace_id=WS, project_id=None, status='in_progress')
        writes = []
        reserve = Mock()

        def provider(argv, **_kwargs):
            if 'status' in argv:
                writes.append(argv)
                row['status'] = 'in_review'
            return Mock(stdout=json.dumps(row).encode())

        with patch.object(collaboration, '_git_scopes', return_value=[scope]), \
                patch('evolis.gateway.multica.subprocess.run', side_effect=provider):
            for number in (1, 2):
                row['status'] = 'in_progress'
                math_workflow._enter_review(self.root, snapshot, cwd, scope, reserve)
                reserve.assert_called_with(reserve=True, write_key=f'math-review:{number}')
                row['status'] = 'in_progress'
                with fails(github.WorkspaceError):
                    math_workflow._enter_review(self.root, snapshot, cwd, scope, reserve)
                equal(len(writes), number)
                decisions.append(dict(kind='checkout', task_name='review', action='revise', to='C'))
        equal(writes[0], writes[1])
        check(issue['workspace_id'] is WS)
        equal(json.loads(json.dumps(multica_intake.binding(snapshot))), issue)
        check(all(not hasattr(arg, 'owner') for arg in writes[0]))
        equal([op.status for op in history(self.root) if op.purpose == 'Multica 状态更新'], ['已回读对账'] * 2)

    def test_same_update_in_another_run_is_not_our_readback(self):
        prefix = route(self.root)
        cmd = [*prefix, 'update', ISSUE, '--status', 'in_review', '--assignee-id', AGENT]
        owner = self.root / ('a' * 32)
        with fails(subprocess.TimeoutExpired):
            exchange(cmd, Mock(side_effect=subprocess.TimeoutExpired(cmd, 1)), cwd=owner)
        key = history(self.root)[0].operation_id
        result = dict(workspace_id=WS, id=ISSUE, status='in_review', assignee_id=AGENT)
        get = [*prefix, 'get', ISSUE]
        exchange(get, lambda: result, cwd=self.root / ('b' * 32))
        exchange(get, lambda: dict(result, assignee_id=RUNTIME), cwd=owner)
        equal(receipts(self.root, key), ['SUBMIT_INTENT', None])
        exchange(get, lambda: result, cwd=owner)
        equal(receipts(self.root, key), ['SUBMIT_INTENT', None, 'RECONCILED'])

    def test_deadline_exhausted_without_process(self):
        with patch('evolis.gateway.multica_observer.which') as resolve, fails(Failure, 'timeout'):
            observe([*route(self.root), 'get', ISSUE], {}, 0)
        resolve.assert_not_called()
        equal(history(self.root)[0].reason, 'timeout')


# A real child process, not a replacement for a hosted Multica review.
_PROVIDER = r"""#!/usr/bin/env python3
import json, sys
from pathlib import Path

base = Path(__file__).parent
ws, issue, ref, runtime = json.loads((base / 'ids').read_text())
record = base / 'comment'
cmd = sys.argv[1:]
if 'workspace' in cmd:
    result = [{'id': ws, 'slug': 'fixture'}]
elif 'runtime' in cmd:
    result = [{'workspace_id': ws, 'id': runtime, 'status': 'online'}]
elif 'runs' in cmd:
    result = []
elif 'get' in cmd:
    result = dict(workspace_id=ws, id=issue, status='in_progress', project_id=None, identifier='TEST-1')
elif 'add' in cmd:
    with (base / 'writes').open('a') as stream:
        stream.write('posted!')
    record.write_text(sys.stdin.read())
    sys.exit('private-content-never-in-history')
elif 'list' in cmd:
    result = [dict(id=ref, issue_id=issue, parent_id=None, content=record.read_text())] if record.exists() else []
else:
    sys.exit(2)
print(json.dumps(result))
"""


@unittest.skipUnless(os.name == 'posix', 'POSIX executable fixture')
class MulticaHTTPTests(dashboard.DashboardHTTPCase):
    def test_delegation_response_lost_then_read_from_new_port_and_dashboard(self):
        root = self.root / 'profiles' / 'evolis'
        cli = self.root.parent / 'multica-fixture'
        cli.write_text(_PROVIDER, encoding='utf-8')
        cli.chmod(0o700)
        (self.root.parent / 'ids').write_text(json.dumps([WS, ISSUE, REF, RUNTIME]), encoding='utf-8')
        config = dict(label='fixture', cli_path=str(cli), auth={'type': 'cli_profile'},
                      server_url='https://multica.invalid', workspace_policy='allowlist', allowed_workspace_ids=[WS])
        multica_integration.save_config(root, dict(enabled=True, default_connection='cli', connections={'cli': config}))
        issue = multica_intake.resolve_issue(root, {'workspace_id': WS, 'issue_id': ISSUE}, repository='Org/Repo')
        snapshot: dict = dict(run_id=self.run_id, definition={'id': 'evolis-development', 'tasks': []}, decisions=[
            dict(kind='task_tool_finished', tool_name=multica_intake.BIND, status='ok', multica_binding=issue)])
        facts = dict(head_sha='a' * 40, pr_number=1, pr_url='https://github.com/Org/Repo/pull/1')

        def authorize(*, reserve, write_key):
            check(reserve)
            snapshot['decisions'].append(dict(kind='delivery_write_intent', write_key=write_key))

        with fails(github.WorkspaceError):
            collaboration.review(root, snapshot, None, facts, authorize, reviewer_id=AGENT)
        equal((self.root.parent / 'writes').read_text(), 'posted!')
        status, _, body = self.get(PATH + '?endpoint=multica')
        equal(status, 200)
        (post,) = [op for op in json.loads(body)['items'] if op['purpose'] == 'Multica 评论委派']
        equal((post['reason'], post['status']), ('cli_exit', '结果未知 · 待回读'))
        equal(post['run_id'], self.run_id)
        url = PATH + '/' + post['operation_id']
        check(PRIVATE_MARKER.encode() not in self.get(url)[2])
        result = collaboration.review(root, snapshot, None, facts, None, reviewer_id=AGENT)
        equal((result['trigger_comment_id'], result['ready']), (REF, False))
        equal((self.root.parent / 'writes').read_text(), 'posted!')
        detail = json.loads(self.get(url)[2])
        equal(detail['operation']['status'], '已回读对账')
        equal([step['receipt'] for step in detail['steps']], ['SUBMIT_INTENT', None, 'RECONCILED'])
        equal(detail['steps'][1]['reason'], 'cli_exit')
        check('Evolis-Review' not in json.dumps(detail))
        equal(self.get(url + '?endpoint=github')[0], 404)
        response = multica_intake.read_issue(root, ISSUE, workspace_id=WS, action='thread', thread_id=REF)
        equal(response['comments'][0]['id'], REF)
        observer = MulticaRuntimeObserver.for_profile(root, issue)
        probe = observer.observe({'runtime_id': RUNTIME}, budget=10)
        equal(probe.cause, 'runtime_online')
        purposes = {item.purpose for item in history(root)}
        check({'Multica 评论回读', 'Multica 状态查询', 'Multica 执行查询'}.issubset(purposes))
