import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from evolis.cli import main
from evolis.trajectory import TrajectoryStore


class TrajectoryCLITest(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.store = TrajectoryStore(self.home, blob_threshold=120)

    def add(self, kind, *, track='agent', observed_at='2026-04-01T00:00:00Z', **fields):
        return self.store.append(track=track, kind=kind, trajectory_id='traj',
                                 observed_at=observed_at, **fields)

    def invoke(self, *args, profile=True):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                code = main(['trajectory', *args, *(['--profile-root', str(self.home)] if profile else [])])
            except SystemExit as exc:
                code = exc.code
        return code, stdout.getvalue(), stderr.getvalue()

    def result(self, *args, **kwargs):
        code, output, error = self.invoke(*args, '--json', **kwargs)
        self.assertEqual((code, error), (0, ''))
        return json.loads(output)

    def test_timeline_filters_and_chronological_order(self):
        late = self.add('task.finished', track='evolis', run_id='run', outcome='ok',
                        observed_at='2026-04-01T00:00:01Z')
        first = self.add('tool.finished', run_id='run', session_id='session', tool='read')
        tied = self.add('turn.finished', run_id='run', session_id='session')
        self.add('tool.finished', run_id='other', session_id='session', tool='read')
        self.add('tool.finished', run_id='run', observed_at='2026-03-31T23:59:59Z')
        view = self.result('timeline', '--run-id', 'run', '--start', '2026-04-01T08:00:00+08:00')
        self.assertEqual(view['schema'], 'evolis.query.trajectory_timeline/v1')
        self.assertEqual([event['event_id'] for event in view['events']], [first, tied, late])
        view = self.result('timeline', '--run-id', 'run', '--session-id', 'session', '--tool', 'read',
                           '--track', 'agent', '--end', '2026-04-01T00:00:01Z')
        self.assertEqual([event['event_id'] for event in view['events']], [first])
        self.assertEqual(self.result('timeline', '--event-id', late)['events'][0]['track'], 'evolis')
        self.assertEqual([event['event_id'] for event in self.result(
            'timeline', '--run-id', 'run', '--start', '2026-04-01T00:00:00Z',
            '--end', '2026-04-01T00:00:01Z')['events']], [first, tied])

    def test_timeline_payloads_require_opt_in_and_blobs_are_verified(self):
        detail = '原始文本\n  spacing\t' * 12
        inline = self.add('turn.started', payload={'password': 'not-for-output'}, summary='hello\nthere')
        blob = self.add('tool.finished', payload={'result': detail, 'api_key': 'not-for-output'})
        code, output, error = self.invoke('timeline')
        self.assertEqual((code, error), (0, ''))
        self.assertEqual(len(output.splitlines()), 2)
        self.assertIn('turn.started', output)
        self.assertIn(r'hello\nthere', output)
        self.assertNotIn('[REDACTED]', output)
        self.assertNotIn('spacing', output)
        for row in self.result('timeline')['events']:
            self.assertNotIn('payload', row)
            self.assertNotIn('payload_ref', row)
        rows = {row['event_id']: row for row in self.result('timeline', '--raw')['events']}
        self.assertEqual(rows[inline]['payload'], {'password': '[REDACTED]'})
        self.assertEqual(rows[blob]['payload'], {'result': detail, 'api_key': '[REDACTED]'})
        next(self.store.blobs.glob('*.json')).write_bytes(b'tampered')
        self.assertEqual(len(self.result('timeline')['events']), 2)
        code, output, error = self.invoke('timeline', '--raw', '--json')
        self.assertEqual((code, output), (1, ''))
        self.assertIn('blob verification failed', error)

    def test_compact_keeps_raw_timeline_readable(self):
        event_id = self.add('tool.finished', payload={'result': 'fixture output ' * 240})
        before = self.result('timeline', '--raw')
        self.assertEqual(before['events'][0]['event_id'], event_id)
        result = self.result('compact')
        self.assertEqual(result['segments_compressed'], 1)
        self.assertGreater(result['bytes_saved'], 0)
        self.assertEqual(self.result('compact'), {'segments_compressed': 0, 'bytes_saved': 0})
        self.assertEqual(self.result('timeline', '--raw'), before)

    def test_stats_filters_groups_and_cost(self):
        dimensions = {'run_id': 'run', 'provider': 'local', 'model': 'sample'}
        usage = {'input_tokens': 1_000_000, 'output_tokens': 0, 'reasoning_tokens': 7}
        self.add('llm.usage', usage=usage, **dimensions)
        self.add('llm.usage', usage={'input_tokens': 0}, run_id='run')
        self.add('llm.usage', track='evolis', usage=usage, **dimensions)
        self.add('turn.finished', outcome='ok', duration_ms=10, usage=usage, **dimensions)
        self.add('turn.finished', outcome='interrupted', duration_ms=30, **dimensions)
        self.add('task.finished', track='evolis', outcome='error', **dimensions)
        self.add('turn.finished', outcome='error', run_id='other')
        price_file = self.home / 'prices.json'
        price_file.write_text(json.dumps({'rates': [
            {'provider': 'local', 'model': 'sample', 'input_tokens': '1.25',
             'output_tokens': '2', 'cache_read_tokens': '0', 'cache_write_tokens': '0'}],
            'usd_to_cny': '7'}), encoding='utf-8')
        stats = self.result('stats', '--run-id', 'run', '--outcome-kind', 'turn.finished',
                            '--group-by', 'provider', '--group-by', 'model', '--pricing', str(price_file))
        self.assertEqual(stats['schema'], 'evolis.query.trajectory_stats/v1')
        self.assertEqual(stats['terminal_events'], 2)
        self.assertEqual(stats['outcome_rates']['interrupted'], 0.5)
        self.assertEqual(stats['outcomes']['error'], 0)
        self.assertEqual(stats['duration_ms'], {'count': 2, 'p50': 10, 'p95': 30})
        self.assertEqual(stats['usage_events'], 2)
        self.assertEqual(stats['tokens'], {**usage, 'cache_read_tokens': None, 'cache_write_tokens': None})
        self.assertEqual(stats['token_reporting']['output_tokens'], 1)
        self.assertEqual(stats['cost'], {'priced_usage_events': 1, 'unpriced_usage_events': 1,
                                         'usd': '1.25', 'cny': '8.75'})
        self.assertEqual([group['dimensions'] for group in stats['groups']], [
            {'provider': 'local', 'model': 'sample'}, {'provider': None, 'model': None}])
        self.assertEqual(stats['groups'][1]['terminal_events'], 0)

    def test_empty_profile_does_not_create_trajectory_storage(self):
        with patch('evolis.cli.shutil.which', side_effect=AssertionError('unexpected Hermes lookup')):
            self.assertEqual(self.result('timeline')['events'], [])
            stats = self.result('stats', '--outcome-kind', 'task.finished')
        self.assertEqual(stats['terminal_events'], 0)
        self.assertIsNone(stats['outcome_rates']['ok'])
        self.assertIsNone(stats['cost']['usd'])
        self.assertEqual(list(self.home.iterdir()), [])

    def test_process_stats_and_append_only_annotation(self):
        task = 'review@sha256:' + 'a' * 64
        workflow = 'demo@sha256:' + 'b' * 64
        tags = {'run_id': 'run', 'task': task, 'workflow': workflow, 'claim_id': 'claim'}
        self.add('task.checkout', track='evolis', payload={'decision': {'action': 'revise',
                 'metadata': {'reason': 'private' * 80}}}, **tags)
        self.add('task.checkout', track='evolis', outcome='blocked', payload={'decision': {'action': 'blocked'}}, **tags)
        self.add('task.checkout', track='evolis', **tags)  # legacy/incomplete evidence
        self.add('tool.finished', outcome='error', **tags)
        self.add('task_tool.finished', track='evolis', outcome='error', **tags)  # no double count
        self.add('tool.finished', outcome='blocked', **tags)
        self.add('tool.finished', **tags)
        self.add('llm.usage', usage={'input_tokens': 20, 'cache_read_tokens': 60, 'cache_write_tokens': 20}, **tags)
        self.add('llm.usage', usage={'input_tokens': 100, 'cache_read_tokens': 900}, **tags)
        self.add('llm.usage', usage={'input_tokens': 0, 'cache_read_tokens': 0, 'cache_write_tokens': 0}, **tags)
        self.add('tool.finished', outcome='error', run_id='another')

        original = list(self.store.events())
        self.assertEqual(self.invoke('annotate', '--run-id', 'absent', '--outcome', 'ok')[:2], (1, ''))
        self.assertEqual(self.invoke('annotate', '--run-id', 'run', '--task', 'unknown', '--outcome', 'ok')[:2], (1, ''))
        receipt = self.result('annotate', '--run-id', 'run', '--task', 'review', '--outcome', 'error')
        self.result('annotate', '--run-id', 'run', '--outcome-label', 'pass',
                    '--author', 'operator-private', '--note', 'private local note')
        local = self.result('annotate', '--run-id', 'run')['annotations']
        self.assertEqual(local[-1]['outcome_label'], 'pass')
        self.assertEqual(local[-1]['author'], 'operator-private')
        artifact = self.result('export-case', 'run')
        self.assertNotIn('operator-private', json.dumps(artifact))
        self.assertNotIn('private local note', json.dumps(artifact))
        self.assertEqual([row for row in self.store.events() if row['kind'] != 'rsi.annotation'], original)
        row, = self.result('timeline', '--event-id', receipt['event_id'])['events']
        self.assertEqual((row['kind'], row['run_id'], row['task'], row['workflow'], row['outcome']),
                         ('rsi.annotation', 'run', task, workflow, 'error'))
        stats = self.result('stats', '--run-id', 'run', '--outcome-kind', 'task.checkout', '--group-by', 'claim_id')
        self.assertEqual((stats['rework_count'], stats['wasted_tool_calls'], stats['cache_hit_rate']), (1, 1, .6))
        self.assertEqual(stats['process_coverage'], {'checkout_events': 3, 'known_checkout_actions': 2,
                         'tool_finishes': 3, 'known_tool_outcomes': 2, 'cache_usage_events': 2, 'cache_input_tokens': 100})
        self.assertEqual((stats['terminal_events'], stats['manual_outcomes']['error'], stats['manual_outcomes']['ok']),
                         (1, 1, 1))
        by_claim = self.result('stats', '--claim-id', 'claim', '--outcome-kind', 'task.checkout')
        self.assertFalse(any(by_claim['manual_outcomes'].values()))
        self.assertEqual(by_claim['rework_count'], 1)

    def test_benchmark_export_is_structural_and_selects_observations_in_window(self):
        markers = ('private-workflow', 'private-task', 'private-prompt', 'private-skill', 'private-model',
                   'private-provider', 'private-run', 'private-input', 'private-output', 'private-unrecognized-kind',
                   'private-comment', '/Users/private-worktree', '0123456789abcdef' * 4)
        workflow, task, prompt, skill, model, provider, run_id, *_ = markers
        self.add('task.checkout', track='evolis', run_id=run_id, workflow=workflow, task=task, prompt=prompt,
                 summary=markers[10], payload={'decision': {'action': 'revise', 'reason': markers[10] * 80}})
        self.add('tool.finished', run_id=run_id, skill=skill, outcome='denied',
                 payload={'arguments': markers[7], 'result': markers[8], 'path': markers[11]})
        self.add('llm.usage', run_id=run_id, model=model, provider=provider,
                 fingerprints={'model': markers[12]}, usage={'input_tokens': 1})
        self.add(markers[9], run_id=run_id, payload={markers[7]: markers[8]})
        self.add('turn.finished', run_id=run_id, outcome='ok', duration_ms=10)
        self.add('task.checkout', track='evolis', run_id='failed-run', outcome='error')
        self.add('task.checkout', track='evolis', run_id='blocked-run', outcome='blocked')
        self.add('tool.finished', outcome='error', duration_ms=900)
        with patch.object(TrajectoryStore, 'resolve_payload', autospec=True,
                          side_effect=TrajectoryStore.resolve_payload) as resolve:
            code, output, error = self.invoke('export', '--selection', 'rework', '--outcome-kind', 'turn.finished')
            self.assertEqual((code, error), (0, ''))
            resolve.assert_not_called()
        for marker in markers:
            self.assertNotIn(marker, output)
        self.assertNotIn('payload', output)
        artifact = json.loads(output)
        case, = artifact['cases']
        self.assertEqual(case['input']['event_kinds']['other'], 1)
        self.assertRegex(case['context_sha256'], r'^[a-f0-9]{64}$')
        self.assertIsNone(case['context']['base_sha_fingerprint'])
        self.assertIsNone(case['assertions']['expected_outcome'])
        self.assertEqual(case['baseline']['duration_ms'], {'count': 1, 'p50': 10, 'p95': 10})
        self.assertEqual(case['baseline']['wasted_tool_calls'], 1)
        self.assertEqual(len(self.result('export', '--selection', 'failed')['cases']), 1)
        self.assertEqual(len(self.result('export')['cases']), 3)
        self.assertEqual(self.result('export', '--selection', 'rework', '--end', '2026-04-01T00:00:00Z')['cases'], [])
        self.assertEqual(self.invoke('export', '--raw')[:2], (2, ''))

    def test_compare_offline_by_fingerprint_with_missing_cost_and_cohorts(self):
        rates = self.home / 'rates.json'
        rates.write_text(json.dumps({'rates': [
            {'provider': 'local', 'model': 'sample', 'input_tokens': '1', 'output_tokens': '0',
             'cache_read_tokens': '0', 'cache_write_tokens': '0'}], 'usd_to_cny': '7'}))
        for run, result, count, milliseconds, prompt in (
                ('before', 'error', 2_000_000, 40, 'prompt-1'), ('after', 'ok', 1_000_000, 25, 'prompt-2')):
            tags = {'run_id': run, 'workflow': 'workflow', 'task': 'task', 'prompt': prompt, 'skill': 'skill',
                    'model': 'sample', 'provider': 'local'}
            self.add('turn.finished', duration_ms=milliseconds, outcome=result, **tags)
            self.add('llm.usage', usage={'input_tokens': count, 'cache_read_tokens': 1_000_000,
                     'cache_write_tokens': 0}, **tags)
        left, right = self.home / 'before.json', self.home / 'after.json'
        for path, run in ((left, 'before'), (right, 'after')):
            path.write_text(json.dumps(self.result('export', '--run-id', run, '--outcome-kind', 'turn.finished',
                                                   '--pricing', str(rates))))
        with patch('evolis.cli._profile_root', side_effect=AssertionError('compare must not resolve a Profile')):
            comparison = self.result('compare', str(left), str(right), profile=False)
        self.assertEqual(comparison['schema'], 'evolis.trajectory.comparison/v1')
        for cohort in ('workflow', 'task', 'skill', 'model'):
            row, = comparison['cohorts'][cohort]
            self.assertEqual(row['delta']['success_rate'], 1)
        self.assertEqual(len(comparison['cohorts']['prompt']), 2)
        self.assertTrue(all(row['delta'] is None for row in comparison['cohorts']['prompt']))
        delta = comparison['overall']['delta']
        self.assertEqual((delta['duration_ms'], delta['tokens']['input_tokens'], delta['tokens']['output_tokens']),
                         ({'p50': -15, 'p95': -15}, -1_000_000, None))
        self.assertAlmostEqual(delta['cache_hit_rate'], 1 / 6)
        self.assertEqual(delta['cost'], {'usd': '-1', 'cny': '-7'})
        changed = json.loads(right.read_text())
        changed['pricing_fingerprint'] = 'a' * 64
        right.write_text(json.dumps(changed))
        self.assertEqual(self.result('compare', str(left), str(right), profile=False)['overall']['delta']['cost'],
                         {'usd': None, 'cny': None})
        changed['baseline']['cost']['usd'] = 'untrusted text that must not be printed'
        right.write_text(json.dumps(changed))
        code, output, error = self.invoke('compare', str(left), str(right), profile=False)
        self.assertEqual((code, output), (1, ''))
        self.assertNotIn('untrusted text', error)

    def test_named_profile_uses_hermes_config_path(self):
        config = self.home / 'config.yaml'
        config.touch()
        event_id = self.add('turn.started')
        with patch('evolis.cli.shutil.which', return_value=str(self.home / 'hermes')), \
                patch('evolis.cli.subprocess.run', return_value=subprocess.CompletedProcess(
                    [], 0, stdout=str(config))) as run:
            view = self.result('timeline', '--profile', 'my-profile', profile=False)
        self.assertEqual(view['events'][0]['event_id'], event_id)
        self.assertEqual(run.call_args.args[0][1:], ['--profile', 'my-profile', 'config', 'path'])

    def test_invalid_query_options_and_pricing(self):
        for args, message in (
            (('timeline', '--start', '2026-04-01T00:00:00'), 'require a timezone'),
            (('timeline', '--start', '2026-04-02T00:00:00Z', '--end', '2026-04-01T00:00:00Z'),
             '--start must not be after --end'),
            (('timeline', '--track', 'unknown'), '--track must be one of'),
            (('stats',), '--outcome-kind'),
            (('stats', '--outcome-kind', 'turn.finished', '--group-by', 'unknown'), '--group-by'),
            (('stats', '--outcome-kind', 'turn.finished', '--group-by', 'track', '--group-by', 'track'),
             '--group-by requires unique dimensions'),
        ):
            with self.subTest(args=args):
                code, output, error = self.invoke(*args)
                self.assertEqual((code, output), (2, ''))
                self.assertIn(message, error)
        price_file = self.home / 'prices.json'
        price_file.write_text('{"rates":[{"provider":"local","model":"sample"}]}', encoding='utf-8')
        code, output, error = self.invoke('stats', '--outcome-kind', 'turn.finished', '--pricing', str(price_file))
        self.assertEqual((code, output), (1, ''))
        self.assertIn('all four billing rates', error)
