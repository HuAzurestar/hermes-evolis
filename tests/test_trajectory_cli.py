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
