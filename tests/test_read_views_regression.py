from html import escape
import http.client
import json
from pathlib import Path
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

from evolis.checkout import Checkout
from evolis.dashboard import DashboardServer, HOST
from evolis.query import Queries
from evolis.run_events import record_hook
import test_workspace


class ReadViewsRegressionTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_workspace.WorkspaceTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.profile = self.fixture.profile
        self.service = self.fixture.service
        self.actor = self.fixture.main
        self.checkout = Checkout(self.service, {})
        self.queries = Queries(self.profile)
        self.created = self.fixture.create()
        self.rid = self.created['run_id']
        self.path = f'/runs/{self.rid}'
        self.server = DashboardServer(0, self.profile)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def get(self, path):
        conn = http.client.HTTPConnection(HOST, self.server.server_port, timeout=5)
        try:
            conn.request('GET', path)
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            return response.read().decode('utf-8')
        finally:
            conn.close()

    def cli(self, *args):
        launcher = Path(__file__).resolve().parents[1] / 'evolis.py'
        result = subprocess.run([sys.executable, str(launcher), *args, '--profile-root',
                                 str(self.profile), '--json'], cwd=self.fixture.root,
                                capture_output=True, check=True, timeout=15)
        return json.loads(result.stdout)

    def tree(self):
        return {p.relative_to(self.profile): p.read_bytes() if p.is_file() else None
                for p in self.profile.rglob('*')}

    def test_attempt_summary_and_separately_recorded_evidence(self):
        path = self.path + '/tasks/a'
        self.assertIn('P · no Checkout recorded', self.get(path))
        self.assertTrue(self.checkout.submit(self.actor, 'a', 'claim')['accepted'])
        initial = {'note': {'kind': 'url', 'ref': 'https://example.invalid/attempt'}}
        self.assertTrue(self.checkout.submit(self.actor, 'a', 'attempt', evidence=initial)['accepted'])
        folder = self.profile / 'evolis' / 'evidence' / self.rid
        folder.mkdir(parents=True)
        (folder / 'recorded.txt').write_text('recorded independently', encoding='utf-8')
        supplemental = {'note': {'kind': 'file', 'ref': 'recorded.txt'}}
        self.assertTrue(self.checkout.record_evidence(self.actor, 'a', {}, supplemental)['recorded'])
        frozen = self.tree()
        result = self.cli('task', 'show', self.rid, 'a')
        self.assertEqual(result['summary'], 'R · attempt (R → R)')
        self.assertEqual((result['submission_revision'], result['evidence']), (2, initial))
        self.assertEqual(result['recorded_evidence'], {'revision': 3, 'evidence': supplemental})
        html = self.get(path)
        self.assertIn('R · attempt (R → R)', html)
        self.assertIn('Recorded Evidence', html)
        self.assertIn('https://example.invalid/attempt', html)
        self.assertIn('recorded independently', self.get(path + '/recorded-evidence/note'))
        self.assertEqual(self.tree(), frozen)
        self.assertFalse(self.checkout.submit(self.actor, 'a', 'fail')['accepted'])
        self.assertEqual(self.queries.task_show(self.rid, 'a')['summary'], 'R · attempt (R → R)')
        self.assertTrue(self.checkout.submit(self.actor, 'a', 'success')['accepted'])
        self.assertIn('S · success (R → S)', self.get(path))

    def test_bounded_utf8_file_previews(self):
        limit = 64 * 1024
        folder = self.profile / 'evolis' / 'evidence' / self.rid
        folder.mkdir(parents=True)
        prefix = b'<tag>' + b'x' * (limit - 6)
        cases = {
            'split': (prefix + '界'.encode() + b'TAIL', prefix.decode()),
            'split-four': (prefix + '😀'.encode() + b'TAIL', prefix.decode()),
            'aligned': (prefix[:-2] + '界'.encode() + b'TAIL', prefix[:-2].decode() + '界'),
            'invalid-prefix': (b'\xff' + b'x' * limit, None),
            'invalid-split': (prefix + b'\xe7x\x8cTAIL', None),
            'incomplete-at-eof': (b'x' * (limit - 1) + b'\xe7\x95', None),
            'exact': (b'x' * limit, 'x' * limit),
        }
        evidence = {}
        for name, (data, _) in cases.items():
            ref = name + '.txt'
            (folder / ref).write_bytes(data)
            evidence[name] = {'kind': 'file', 'ref': ref}
        self.assertTrue(self.checkout.submit(self.actor, 'a', 'claim')['accepted'])
        self.assertTrue(self.checkout.submit(self.actor, 'a', 'success', evidence=evidence)['accepted'])
        frozen = self.tree()
        for name, (data, expected) in cases.items():
            with self.subTest(case=name):
                html = self.get(self.path + '/tasks/a/evidence/' + name)
                if expected is None:
                    self.assertIn('No UTF-8 text preview', html)
                    self.assertNotIn('<pre>', html)
                else:
                    self.assertIn('<pre>' + escape(expected) + '</pre>', html)
                    self.assertEqual('Preview limited to the first 64 KiB.' in html, len(data) > limit)
                    self.assertNotIn('TAIL', html)
                    self.assertNotIn('\ufffd', html)
        self.assertEqual(self.tree(), frozen)

    def test_real_tool_timeline_contains_only_allowed_business_fields(self):
        self.assertTrue(self.checkout.submit(self.actor, 'a', 'claim')['accepted'])
        marker = 'private-worktree-marker.txt'
        (Path(self.created['workspace']['worktree']) / marker).write_text('not a timeline field', encoding='utf-8')
        call = self.fixture.dispatch()
        self.assertIn(marker, call['status'])
        cid = call['call_id']
        failed_id = self.fixture.dispatch(args={'unexpected': marker})['call_id']
        receipt = self.service.operation(self.actor, cid)
        self.assertEqual((receipt['outcome'], receipt['receipt']['status']), ('recorded', 'ok'))
        record_hook(self.service, self.actor, {'hook': 'post_llm_call', 'turn_id': 'host-turn'})
        frozen = self.tree()
        for scope in ((), ('--task', 'a')):
            with self.subTest(scope=scope):
                events = self.cli('events', self.rid, *scope)['events']
                self.assertTrue(any(e['source'] == 'hermes' for e in events))
                for call_id, status, revisions in ((cid, 'ok', [2, 3]), (failed_id, 'error', [4, 5])):
                    pair = [e for e in events if (e.get('decision') or {}).get('call_id') == call_id]
                    self.assertEqual([e['revision'] for e in pair], revisions)
                    self.assertEqual([e['kind'] for e in pair], ['task_tool_started', 'task_tool_finished'])
                    for e in pair:
                        self.assertEqual((e['source'], e['task_name']), ('evolis', 'a'))
                        self.assertEqual(e['decision']['tool_name'], 'evolis_git_status')
                        self.assertFalse({'result', 'experiment_result', 'error', 'args', 'claim_id', 'binding_id'}
                                         .intersection(e['decision']))
                    self.assertEqual(pair[-1]['decision']['status'], status)
                self.assertNotIn(marker, json.dumps(events))
        self.assertEqual(self.cli('events', self.rid, '--task', 'b')['events'], [])
        for path in (self.path, self.path + '/tasks/a'):
            html = self.get(path)
            self.assertEqual(html.count(f'<dd>{cid}</dd>'), 2)
            self.assertIn('Task tool started', html)
            self.assertIn('Task tool finished', html)
            self.assertNotIn(marker, html)
        self.assertEqual(self.tree(), frozen)

    def test_single_snapshot_per_detail_response_during_real_checkout(self):
        for suffix in ('', '/tasks/a'):
            with self.subTest(path=suffix):
                if suffix:
                    self.actor = self.fixture.other
                    self.rid = self.fixture.create(self.actor)['run_id']
                url = f'/runs/{self.rid}{suffix}'
                self.assertTrue(self.checkout.submit(self.actor, 'a', 'claim')['accepted'])
                views = self.server.run_views
                assert views is not None
                store = views.queries.store
                read = store.read
                calls = []

                def after_read(run_id):
                    snapshot = read(run_id)
                    calls.append(snapshot['revision'])
                    if len(calls) == 1:
                        self.assertTrue(self.checkout.submit(self.actor, 'a', 'success')['accepted'])
                        record_hook(self.service, self.actor, {'hook': 'post_llm_call', 'turn_id': 'newer-turn'})
                    return snapshot

                with patch.object(store, 'read', side_effect=after_read):
                    html = self.get(url)
                self.assertIn('<dt>Revision</dt><dd>1</dd>', html)
                self.assertIn('<dt>State</dt><dd>' + ('R' if suffix else '执行暂停（无活跃租约）') + '</dd>', html)
                self.assertNotIn('latest revision 2', html)
                self.assertNotIn('newer-turn', html)
                self.assertEqual(calls, [1])
                frozen = self.tree()
                fresh = self.get(url)
                self.assertIn('<dt>Revision</dt><dd>2</dd>', fresh)
                self.assertIn('latest revision 2', fresh)
                self.assertIn('<dt>State</dt><dd>' + ('S' if suffix else '待认领') + '</dd>', fresh)
                self.assertEqual(self.tree(), frozen)
