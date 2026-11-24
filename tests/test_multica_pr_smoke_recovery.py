"""POLA-55: exercise the host adapter across real process loss, never network I/O."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from uuid import uuid4

from evolis.run_store import RunConflictError


ROOT = Path(__file__).resolve().parents[1]
ADAPTER = ROOT / 'examples' / 'multica-pr-smoke' / 'driver.py'
spec = importlib.util.spec_from_file_location('multica_smoke_driver', ADAPTER)
assert spec is not None and spec.loader is not None
smoke = importlib.util.module_from_spec(spec)
spec.loader.exec_module(smoke)

HEAD = 'a' * 40
ISSUE = 'local-issue'
TRIGGER = 'original-trigger'
RUNNER = 'original-reviewer-run'
REPLY = 'original-reply'


class LocalPort:
    workspace = 'local-workspace'
    reviewer = 'local-reviewer'

    def __init__(self, root, mode):
        self.root, self.mode = root, mode

    def effect(self, stage, **detail):
        with (self.root / 'writes.jsonl').open('a', encoding='utf-8') as log:
            log.write(json.dumps({'stage': stage, **detail}) + '\n')
            log.flush()
            os.fsync(log.fileno())

    def issue(self, rid, _cwd):
        self.effect('issue', run=rid)
        return {'issue_id': ISSUE}

    def draft(self, rid, _cwd, issue):
        assert issue == {'issue_id': ISSUE}
        self.effect('draft', run=rid)
        return {'head': HEAD, 'number': 1}

    def review_message(self, p):
        return f'Review local PR #{p["number"]}, exact head:\n{p["head"]}'

    def check_review_target(self, issue, p):
        assert issue == {'issue_id': ISSUE} and p == {'head': HEAD, 'number': 1}
        if self.mode == 'target-moved':
            raise smoke.WorkspaceError('local PR no longer has the requested head')

    def send_review(self, request):
        if self.mode not in ('loss', 'initial-finished', 'merge-loss'):
            raise AssertionError('Restart must never send or recreate a review')
        self.effect('review', request=request, trigger=TRIGGER)
        if self.mode == 'loss':
            os._exit(76)  # The fixture accepted the request; no post response or tool receipt.
        return TRIGGER

    def reviewer_runs(self, issue_id):
        assert issue_id == ISSUE
        if self.mode == 'no-run-for-recorded-receipt':
            raise AssertionError('Recorded receipt must not query the reviewer again')
        if self.mode == 'no-run':
            return []
        run = {'workspace_id': self.workspace, 'issue_id': ISSUE, 'agent_id': self.reviewer,
               'trigger_comment_id': TRIGGER, 'id': RUNNER, 'status': 'completed'}
        variants = {'wrong-run-agent': ('agent_id', 'different'), 'wrong-issue': ('issue_id', 'different'),
                    'wrong-workspace': ('workspace_id', 'different'), 'pending': ('status', 'running')}
        if self.mode in variants:
            key, value = variants[self.mode]
            run[key] = value
        if self.mode == 'duplicate-run':
            return [run, {**run, 'id': 'second-reviewer-run'}]
        if self.mode == 'duplicate-trigger':
            return [run, {**run, 'id': 'second-reviewer-run', 'trigger_comment_id': 'second-trigger'}]
        return [run]

    def thread(self, issue_id, trigger):
        assert issue_id == ISSUE
        original, = [r for r in writes(self.root) if r['stage'] == 'review']
        message = original['request']['message']
        if self.mode == 'wrong-request':
            message = message.replace(original['request']['marker'], 'a different run and call')
        root = {'id': trigger, 'content': message}
        if self.mode == 'no-reply':
            return [root]
        head = 'b' * 40 if self.mode == 'wrong-head' else HEAD
        verdict = {'fail': 'REVIEW_FAIL', 'blocked': 'REVIEW_BLOCKED'}.get(self.mode, 'REVIEW_PASS')
        content = f'{verdict}\n{head}\n' + ('' if self.mode == 'no-evidence' else 'Verified local PR fixture.')
        reply = {'id': REPLY, 'content': content, 'parent_id': trigger,
                 'author_type': 'member' if self.mode == 'wrong-author-type' else 'agent',
                 'author_id': 'different' if self.mode == 'wrong-reply-agent' else self.reviewer}
        if self.mode == 'duplicate-reply':
            return [root, reply, {**reply, 'id': 'duplicate'}]
        return [root, reply]

    def merge(self, rid, _cwd, issue, p, review):
        assert issue['issue_id'] == ISSUE and p['head'] == HEAD and review == expected_review()
        self.effect('merge', run=rid, review=review)
        if self.mode == 'merge-loss':
            os._exit(78)
        return {'sha': 'c' * 40}

    def close(self, rid, _cwd, issue, p, review, merge):
        assert issue['issue_id'] == ISSUE and p['head'] == HEAD and review == expected_review()
        assert merge == {'sha': 'c' * 40}
        self.effect('close', run=rid)
        return {'status': 'done'}


def expected_review():
    return {'verdict': 'REVIEW_PASS', 'head': HEAD, 'review_run_id': RUNNER,
            'trigger': TRIGGER, 'reply': REPLY, 'agent': LocalPort.reviewer}


def writes(root):
    return [json.loads(line) for line in (root / 'writes.jsonl').read_text(encoding='utf-8').splitlines()]


def worker(root, mode):
    driver = smoke.Driver(root, LocalPort(root, mode))
    if mode in ('initial-finished', 'reconciled-before-checkout'):
        submit = driver.checkout.submit

        def cut(caller, stage, action, **kwargs):
            if stage == 'review' and action == 'success':
                os._exit(77)
            return submit(caller, stage, action, **kwargs)

        driver.checkout.submit = cut
    if mode == 'stop-during-read':
        original = driver.port.thread

        def stop_then_read(issue, trigger):
            driver.service.store.set_execution(driver.rid, allowed=False)
            return original(issue, trigger)

        driver.port.thread = stop_then_read
    initial = ('loss', 'initial-finished', 'merge-loss')
    try:
        print(json.dumps(driver.run(resume=mode not in initial)))
    except (smoke.WorkspaceError, ValueError, OSError, RunConflictError) as exc:
        sys.exit(str(exc))


class ReviewRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        fixture = self.root / 'fixture'
        git = ['git', '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false', '-c', 'commit.gpgsign=false']
        subprocess.run([*git, 'init', '-q', '--object-format=sha1', str(fixture)], check=True)
        git += ['-C', str(fixture)]
        tree = subprocess.check_output([*git, 'mktree'], input=b'').decode().strip()
        oid = subprocess.check_output([*git, '-c', 'user.name=Local Fixture', '-c',
                                       'user.email=fixture@example.invalid', 'commit-tree', tree],
                                      input=b'Local fixture\n').decode().strip()
        subprocess.run([*git, 'update-ref', 'HEAD', oid], check=True)
        self.service = smoke.SessionBinding(self.root / 'profile')

    def step(self, mode, expected):
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith('GIT_')}
        env.update(PYTHONPATH=str(ROOT / 'src'), PYTHONDONTWRITEBYTECODE='1',
                   GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL='file')
        proc = subprocess.run([sys.executable, str(Path(__file__).resolve()), '--worker', str(self.root), mode],
                              cwd=ROOT, capture_output=True, text=True, env=env, timeout=20)
        self.assertEqual(proc.returncode, expected, (mode, proc.stdout, proc.stderr))
        return proc

    def read(self):
        identity = json.loads((self.root / 'identity.json').read_text(encoding='utf-8'))
        self.rid = identity['run_id']
        self.caller = smoke.Caller(identity['controller'], smoke.ROUTE)
        return self.service.store.read(self.rid)

    def lose_response(self):
        self.step('loss', 76)
        snapshot = self.read()
        self.assertEqual(snapshot['task_states'], dict(zip(smoke.STAGES, 'SSRCC')))
        self.assertEqual(snapshot['revision'], 10)
        start, = smoke.starts_for(snapshot, 'review')
        self.assertEqual(self.service.operation(self.caller, start['call_id']), {
            'run_id': self.rid, 'revision': 10, 'operation_id': start['call_id'],
            'task_name': 'review', 'outcome': 'unknown'})
        external, = [w for w in writes(self.root) if w['stage'] == 'review']
        self.assertEqual(external['request'], start['request'])
        self.assertIn(f'run={self.rid} call={start["call_id"]}', external['request']['message'])
        return snapshot, start

    def test_restarts_same_run_same_request_without_a_second_send(self):
        initial, start = self.lose_response()
        result = json.loads(self.step('resume', 0).stdout)
        final = self.read()
        self.assertEqual(result['run_id'], initial['run_id'])
        self.assertEqual(final['task_states'], dict.fromkeys(smoke.STAGES, 'S'))
        self.assertEqual(final['revision'], 20)
        self.assertEqual(final['decisions'][:10], initial['decisions'])
        self.assertEqual([r['run_id'] for r in self.service.store.list_runs()], [self.rid])
        self.assertEqual(result['results']['review'], expected_review())
        recovered, = [d for d in final['decisions'] if d['kind'] == smoke.RECONCILED]
        self.assertEqual(recovered['original_call_id'], start['call_id'])
        self.assertEqual(recovered['claim_id'], start['claim_id'])
        self.assertEqual(recovered['binding_id'], start['binding_id'])
        self.assertNotEqual(recovered['operation_id'], start['call_id'])
        self.assertEqual(recovered['result'], expected_review())
        accepted, = [d for d in final['decisions'] if d['kind'] == 'checkout'
                     and d['task_name'] == 'review' and d['action'] == 'success']
        self.assertEqual(accepted['metadata']['operation'], recovered['operation_id'])
        self.assertEqual(accepted['task_states'], {'review': 'S', 'merge': 'P'})
        self.assertEqual(self.service.operation(self.caller, start['call_id'])['outcome'], 'unknown')
        self.assertEqual([w['stage'] for w in writes(self.root)], list(smoke.STAGES))
        self.assertEqual(json.loads(self.step('resume', 0).stdout), result)
        self.assertEqual(self.read(), final)
        self.assertEqual([w['stage'] for w in writes(self.root)], list(smoke.STAGES))
        print(f'POLA-55 recovered: run={self.rid} original={start["call_id"]} '
              f'reconciliation={recovered["operation_id"]} revision=10->20 sends=1 states=SSSSS')

    def test_unverified_review_leaves_run_bytes_and_effects_unchanged(self):
        _, start = self.lose_response()
        path = self.service.store._path(self.rid)
        before, effects = path.read_bytes(), writes(self.root)
        for mode in ('no-run', 'pending', 'no-reply', 'no-evidence', 'wrong-head', 'wrong-request',
                     'wrong-run-agent', 'wrong-reply-agent', 'wrong-author-type', 'wrong-issue', 'wrong-workspace',
                     'duplicate-run', 'duplicate-trigger', 'duplicate-reply', 'fail', 'blocked', 'target-moved'):
            with self.subTest(mode=mode):
                proc = self.step(mode, 1)
                expected = 'local PR no longer has the requested head' if mode == 'target-moved' else (
                    f'original call {start["call_id"]} remains unknown; merge and close are locked')
                self.assertIn(expected, proc.stderr)
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(writes(self.root), effects)
        self.assertEqual([r['run_id'] for r in self.service.store.list_runs()], [self.rid])

    def test_restart_accepts_distinct_reconciliation_committed_before_checkout(self):
        _, original = self.lose_response()
        self.step('reconciled-before-checkout', 77)
        interim = self.read()
        self.assertEqual(interim['revision'], 11)
        self.assertEqual(interim['task_states'], dict(zip(smoke.STAGES, 'SSRCC')))
        self.assertEqual(interim['decisions'][-1]['kind'], smoke.RECONCILED)
        self.assertEqual(interim['decisions'][-1]['original_call_id'], original['call_id'])
        self.step('no-run-for-recorded-receipt', 0)
        self.assertEqual(self.read()['revision'], 20)
        self.assertEqual([w['stage'] for w in writes(self.root)], list(smoke.STAGES))

    def test_restart_reuses_original_success_receipt_committed_before_checkout(self):
        self.step('initial-finished', 77)
        interim = self.read()
        start, = smoke.starts_for(interim, 'review')
        self.assertEqual(self.service.operation(self.caller, start['call_id'])['receipt']['result'], expected_review())
        self.step('no-run-for-recorded-receipt', 0)
        self.assertFalse(any(d['kind'] == smoke.RECONCILED for d in self.read()['decisions']))
        self.assertEqual([w['stage'] for w in writes(self.root)], list(smoke.STAGES))

    def test_concurrent_stop_rejects_reconciliation_and_later_resume_does_not_revive_claim(self):
        initial, _ = self.lose_response()
        self.step('stop-during-read', 1)
        stopped = self.read()
        self.assertEqual(stopped['revision'], 11)
        self.assertEqual(stopped['decisions'][-1]['kind'], 'run_stop')
        self.assertEqual(stopped['task_states'], initial['task_states'])
        self.service.store.set_execution(self.rid, allowed=True)
        self.assertIn('superseded or stopped', self.step('resume', 1).stderr)
        self.assertEqual(self.read()['revision'], 12)
        self.assertEqual([w['stage'] for w in writes(self.root)], ['issue', 'draft', 'review'])

    def test_takeover_refuses_original_binding(self):
        initial, _ = self.lose_response()
        self.service.takeover(self.rid, f'new-caller-{uuid4().hex}', expected_revision=10)
        before = self.service.store._path(self.rid).read_bytes()
        self.assertIn('no bound Run', self.step('resume', 1).stderr)
        self.assertEqual(self.service.store._path(self.rid).read_bytes(), before)
        self.assertEqual(self.read()['task_states'], initial['task_states'])
        self.assertEqual([w['stage'] for w in writes(self.root)], ['issue', 'draft', 'review'])

    def test_unknown_merge_is_not_replayed(self):
        self.step('merge-loss', 78)
        initial = self.read()
        self.assertEqual(initial['task_states'], dict(zip(smoke.STAGES, 'SSSRC')))
        self.assertIn('merge: unknown; refusing replay', self.step('resume', 1).stderr)
        self.assertEqual(self.read(), initial)
        self.assertEqual([w['stage'] for w in writes(self.root)], ['issue', 'draft', 'review', 'merge'])


if __name__ == '__main__':
    if sys.argv[1:2] == ['--worker']:
        worker(Path(sys.argv[2]), sys.argv[3])
    else:
        unittest.main()
