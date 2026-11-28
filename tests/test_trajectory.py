from concurrent.futures import ThreadPoolExecutor
import tempfile
import unittest

from evolis.trajectory import TOKEN_FIELDS, TrajectoryStore
from evolis.trajectory_stats import BILLABLE, Pricing, summarize


class TrajectoryTest(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.store = TrajectoryStore(home.name, blob_threshold=120)

    def add(self, kind, *, track='agent', **fields):
        return self.store.append(track=track, kind=kind, trajectory_id='trajectory-1', **fields)

    def test_raw_payload_redacted_before_jsonl_or_blob(self):
        result = '原文\n\t  有空格\n' * 20
        self.add('tool.finished', outcome='error', tool='terminal', payload={
            'args': {'password': 'example-unsafe-password', 'input_tokens': 17},
            'result': result,
            'error': 'Traceback\nAuthorization: Bearer example-unsafe-header\nraw failure\n',
        })
        self.add('turn.started', payload='原样记录')
        failed, turn = list(self.store.events(trajectory_id='trajectory-1'))
        self.assertNotIn('payload', failed)
        self.assertEqual(failed['usage'], dict.fromkeys(TOKEN_FIELDS))
        self.assertEqual(self.store.resolve_payload(failed), {
            'args': {'password': '[REDACTED]', 'input_tokens': 17}, 'result': result,
            'error': 'Traceback\nAuthorization: [REDACTED]\nraw failure\n',
        })
        self.assertEqual(turn['payload'], '原样记录')
        for path in self.store.root.rglob('*'):
            if path.is_file():
                self.assertNotIn(b'example-unsafe-', path.read_bytes())
        next(self.store.blobs.glob('*.json')).write_bytes(b'invalid')
        with self.assertRaisesRegex(ValueError, 'blob verification failed'):
            self.store.resolve_payload(failed)

    def test_basic_prose_preserved_but_auth_header_masked(self):
        eid = self.add('turn.started', payload='Basic usage: a basic example\nAuthorization: Basic dGVzdDp0ZXN0')
        event = next(self.store.events(event_id=eid))
        self.assertEqual(self.store.resolve_payload(event),
                         'Basic usage: a basic example\nAuthorization: [REDACTED]')

    def test_claim_does_not_create_empty_outcome_group(self):
        self.add('task.checkout', track='evolis', task='claim-only')
        self.add('task.checkout', track='evolis', task='terminal', outcome='error')
        result = summarize(self.store.events(), outcome_kind='task.checkout', group_by=('task',))
        self.assertEqual([x['dimensions'] for x in result['groups']], [{'task': 'terminal'}])

    def test_both_tracks_and_utc_window(self):
        old = self.add('tool.finished', run_id='run-1', observed_at='2026-04-01T08:00:00+08:00')
        latest = self.add('task.finished', track='evolis', run_id='run-1', task='verify@sha256:aa',
                          observed_at='2026-04-01T00:00:01+00:00', outcome='ok')
        self.assertEqual([e['event_id'] for e in self.store.events(run_id='run-1')], [old, latest])
        self.assertEqual([e['event_id'] for e in self.store.events(track='evolis', task='verify@sha256:aa')], [latest])
        self.assertEqual([e['event_id'] for e in self.store.events(end='2026-04-01T00:00:01Z')], [old])
        with self.assertRaisesRegex(ValueError, 'unknown trajectory filter'):
            list(self.store.events(**{'x); drop table events; --': 'no'}))

    def test_rebuild_and_torn_tail(self):
        initial = self.add('session.started')
        committed = self.store.log.read_bytes()
        self.store.index.unlink()
        with self.store.log.open('ab') as stream:
            stream.write(b'{"incomplete":')
        self.assertEqual([e['event_id'] for e in self.store.events()], [initial])
        latest = self.add('session.finished')
        self.assertTrue(self.store.log.read_bytes().startswith(committed))
        self.assertNotIn(b'incomplete', self.store.log.read_bytes())
        self.assertEqual([e['event_id'] for e in self.store.events()], [initial, latest])

    def test_parallel_appends(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = set(pool.map(lambda i: self.add('tool.finished', payload={'index': i}), range(16)))
        events = list(self.store.events())
        self.assertEqual(len(events), 16)
        self.assertEqual({e['event_id'] for e in events}, ids)
        self.assertEqual({e['payload']['index'] for e in events}, set(range(16)))

    def test_rollup_keeps_unknowns_and_does_not_count_duplicated_usage(self):
        tags = {'run_id': 'a', 'agent_runtime': 'Hermes', 'provider': 'local', 'model': 'sample'}
        usage = dict(zip(BILLABLE, (100000, 200000, 300000, 400000)))
        self.add('llm.usage', usage=usage, **tags)
        self.add('llm.usage', usage={'input_tokens': 0}, **tags)
        self.add('turn.finished', outcome='ok', usage=usage, duration_ms=10, **tags)
        self.add('turn.finished', outcome='interrupted', duration_ms=40, **tags)
        self.add('task.finished', track='evolis', outcome='error', **tags)
        self.add('turn.finished', outcome='error', run_id='b')
        pricing = Pricing({('local', 'sample'): dict(zip(BILLABLE, ('1', '2', '0.5', '3')))}, usd_to_cny='7')
        stats = summarize(self.store.events(), outcome_kind='turn.finished', group_by=('run_id',), pricing=pricing)
        self.assertEqual(stats['terminal_events'], 3)
        self.assertEqual(stats['outcome_rates']['interrupted'], 1 / 3)
        self.assertEqual(stats['duration_ms'], {'count': 2, 'p50': 10, 'p95': 40})
        self.assertEqual(stats['tokens'], {**usage, 'reasoning_tokens': None})
        self.assertEqual(stats['token_reporting']['input_tokens'], 2)
        self.assertEqual(stats['agent_runtimes'], [{'value': 'Hermes', 'count': 2}])
        self.assertEqual(stats['cost'], {'priced_usage_events': 1, 'unpriced_usage_events': 1,
                                         'usd': '1.85', 'cny': '12.95'})
        self.assertEqual(stats['groups'][1]['dimensions'], {'run_id': 'b'})
        self.assertIsNone(stats['groups'][1]['tokens']['input_tokens'])
