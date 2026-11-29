from concurrent.futures import ThreadPoolExecutor
import html
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from evolis.dashboard_rsi import (FeedbackForbidden, benchmark_bytes, render_bad_case_links,
                                 render_bad_case_preview, render_feedback, submit_feedback)
from evolis.query import QueryNotFound
from evolis.run_store import RunStore, _publish, _writer_lock
from evolis.trajectory import TrajectoryStore
from evolis.trajectory_business import tags
from evolis.trajectory_rsi import AnnotationError, annotations
from evolis.workflow import CapabilityRegistry


class DashboardRSITests(unittest.TestCase):
    token = 'fixture-csrf-token'

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / 'workflow').mkdir()
        (self.root / 'task').mkdir()
        (self.root / 'workflow/demo.yaml').write_text(
            'schema: evolis.workflow/v1\nid: demo\ntasks: '
            '[{id: A, uses: card, rely: []}, {id: B, uses: card, rely: [A]}]\n', encoding='utf-8')
        (self.root / 'task/card.yaml').write_text(
            'title: Check\nguide: private-guide-marker\ntools: []\nacceptance: []\n', encoding='utf-8')
        self.runs = RunStore(self.root)
        self.snapshot = self.runs.create('demo', CapabilityRegistry({}, {}))
        self.run_id = self.snapshot['run_id']
        self.task = tags(self.snapshot, 'A')['task']
        self.other_task = tags(self.snapshot, 'B')['task']
        self.store = TrajectoryStore(self.root, blob_threshold=64)

    def form(self, **fields):
        return urlencode({'token': self.token, 'label': 'ui_quality', **fields}).encode('ascii')

    def submit(self, data=None, *, run_id=None, task=None):
        return submit_feedback(self.root, run_id or self.run_id, self.form() if data is None else data,
                               token=self.token, task=task)

    def observe(self, task=None, *, action='success', outcome='ok', run_id=None):
        run_id = run_id or self.run_id
        return self.store.append(track='evolis', kind='task.checkout', trajectory_id=run_id, run_id=run_id,
                                 task=task, workflow=tags(self.snapshot)['workflow'], outcome=outcome,
                                 payload={'decision': {'action': action}, 'detail': 'private-tool-marker' * 20})

    def test_feedback_appends_exact_frozen_task_without_modifying_run(self):
        self.observe(self.task)
        self.observe('A@sha256:' + 'c' * 64)
        before = self.runs.read(self.run_id)
        with patch('evolis.trajectory._writer_lock', wraps=_writer_lock) as lock:
            first = self.submit(self.form(note='<review> & text api_key=secret-fixture'), task='A')
        # One lock to validate the observed target, one to publish the annotation.
        self.assertEqual([call.args[0] for call in lock.call_args_list], [self.store.root / 'writer.lock'] * 2)
        second = self.submit(self.form(label='pass'))
        self.assertEqual(self.runs.read(self.run_id), before)
        history = annotations(self.store, run_id=self.run_id)
        self.assertEqual([(r['event_id'], r['task'], r['outcome']) for r in history],
                         [(first, self.task, 'error'), (second, None, 'ok')])
        task_view = render_feedback(self.root, self.run_id, action='/p/child/run/feedback', token=self.token, task='A')
        self.assertIn('action="/p/child/run/feedback"', task_view)
        self.assertIn('value="fixture-csrf-token"', task_view)
        self.assertIn('&lt;review&gt; &amp; text api_key=[REDACTED]', task_view)
        self.assertNotIn('secret-fixture', task_view)
        self.assertNotIn('<review>', task_view)
        run_view = render_feedback(self.root, self.run_id, action='/unused')
        self.assertNotIn('<form', run_view)
        self.assertNotIn('&lt;review&gt;', run_view)
        self.assertIn('<strong>pass</strong>', run_view)

    def test_invalid_form_tokens_and_targets_do_not_append(self):
        before = self.store.log.read_bytes()
        for bad in (self.form(label='unknown'), self.form(note='x' * 241), self.form(note='line\nline'),
                    self.form(note='\x00'), self.form(run_id='other'), self.form() + b'&label=pass',
                    b'token=%FF', b'token=%0', b'x' * 4097):
            with self.subTest(bad=bad[:100]), self.assertRaises(AnnotationError):
                self.submit(bad)
        for bad in (b'label=pass', self.form(token='wrong'), self.form(token='非')):
            with self.subTest(bad=bad), self.assertRaises(FeedbackForbidden):
                self.submit(bad)
        for invalid in ('../run', 'a' * 32):
            with self.subTest(run_id=invalid), self.assertRaises(QueryNotFound):
                self.submit(run_id=invalid)
        with self.assertRaises(QueryNotFound):
            self.submit(task='missing')
        self.observe('B@sha256:' + 'c' * 64)
        after_observe = self.store.log.read_bytes()
        self.assertTrue(after_observe.startswith(before))
        with self.assertRaises(AnnotationError):
            self.submit(task='B')
        self.assertEqual(self.store.log.read_bytes(), after_observe)
        self.assertFalse(annotations(self.store, run_id=self.run_id))
        with tempfile.TemporaryDirectory() as other_profile:
            with self.assertRaises(QueryNotFound):
                submit_feedback(other_profile, self.run_id, self.form(), token=self.token)

    def test_concurrent_feedback_keeps_each_append(self):
        self.observe(self.task)
        notes = [f'fixture reason {number}' for number in range(8)]
        with ThreadPoolExecutor(max_workers=4) as workers:
            written = list(workers.map(lambda note: self.submit(self.form(note=note), task='A'), notes))
        rows = annotations(self.store, run_id=self.run_id, task=self.task)
        self.assertCountEqual([row['event_id'] for row in rows], written)
        self.assertCountEqual([row['note'] for row in rows], notes)

    def test_preview_download_share_projection_and_do_not_load_payloads(self):
        raw_sha = 'a' * 40
        self.snapshot['workspace'] = {'base_sha': raw_sha, 'path': '/private/repository'}
        _publish(self.runs._path(self.run_id), self.snapshot)
        event_id = self.observe(self.task, action='revise', outcome='ok')
        self.observe(self.other_task)
        other_run = self.runs.create('demo', CapabilityRegistry({}, {}))['run_id']
        self.observe(self.task, outcome='denied', run_id=other_run)
        self.store.append(track='agent', kind='llm.usage', trajectory_id='private-session-id',
                          run_id=self.run_id, task=self.task, provider='private-provider', model='private-model',
                          prompt='private-prompt', payload={'messages': ['private-conversation']},
                          usage={'input_tokens': 17})
        annotation_id = self.submit(self.form(note='private-feedback-reason'), task='A')
        before = self.store.log.read_bytes()
        with patch.object(TrajectoryStore, 'events', side_effect=AssertionError('read full envelope')), \
             patch.object(TrajectoryStore, 'resolve_payload', side_effect=AssertionError('read payload')):
            data = benchmark_bytes(self.root, self.run_id, task='A')
            self.assertEqual(data, benchmark_bytes(self.root, self.run_id, task='A'))
            revised = json.loads(benchmark_bytes(self.root, self.run_id, task='A', selection='rework'))
            empty = benchmark_bytes(self.root, self.run_id, task='B')
            whole = json.loads(benchmark_bytes(self.root, self.run_id))
        artifact = json.loads(data)
        self.assertEqual(artifact['schema'], 'evolis.trajectory.benchmark/v1')
        self.assertEqual(len(artifact['cases']), 1)
        self.assertEqual(artifact['baseline']['manual_outcomes']['error'], 1)
        self.assertEqual(artifact['baseline']['terminal_events'], 1)
        self.assertEqual(artifact['baseline']['tokens']['input_tokens'], 17)
        self.assertEqual(artifact['cases'], revised['cases'])
        self.assertEqual(whole['baseline']['terminal_events'], 2)
        self.assertIsNotNone(artifact['cases'][0]['context']['base_sha_fingerprint'])
        preview = render_bad_case_preview(data, download_path='/p/child/export?download=1&selection=failed')
        self.assertIn('download=1&amp;selection=failed', preview)
        self.assertEqual(html.unescape(preview.split('<pre>')[1].split('</pre>')[0]).encode('ascii'), data)
        for private in ('private-', self.run_id, other_run, self.task, event_id, annotation_id, raw_sha, 'payload_ref'):
            self.assertNotIn(private, data.decode('ascii'))
            self.assertNotIn(private, preview)
        self.assertEqual(json.loads(empty)['cases'], [])
        self.assertNotIn('href=', render_bad_case_preview(empty, download_path='/p/child/export'))
        self.assertIn('/p/child/export?selection=rework', render_bad_case_links('/p/child/export'))
        self.assertEqual(self.store.log.read_bytes(), before)
        with self.assertRaises(AnnotationError):
            benchmark_bytes(self.root, self.run_id, selection='unknown')
        with self.assertRaises(QueryNotFound):
            benchmark_bytes(self.root, 'b' * 32)
