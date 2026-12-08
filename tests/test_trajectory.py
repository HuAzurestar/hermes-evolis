from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
import json
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from evolis.trajectory import DEFAULT_BLOB_THRESHOLD, INDEX_VERSION, SCHEMA, TOKEN_FIELDS, TrajectoryStore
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

    def test_default_blob_threshold_and_exact_boundary(self):
        store = TrajectoryStore(self.store.root.parent)
        self.assertEqual(DEFAULT_BLOB_THRESHOLD, 2048)
        at_limit = 'a' * (DEFAULT_BLOB_THRESHOLD - 2)  # two JSON quotes
        ids = [store.append(track='agent', kind='tool.finished', trajectory_id='s', payload=payload)
               for payload in (at_limit, at_limit + 'b')]
        inline, blob = [next(store.events(event_id=event_id)) for event_id in ids]
        self.assertEqual(inline['payload'], at_limit)
        self.assertNotIn('format', blob['payload_ref'])
        self.assertEqual(store.resolve_payload(blob), at_limit + 'b')

    def test_rotation_replays_unindexed_append_and_preserves_history_after_compaction(self):
        store = TrajectoryStore(self.store.root.parent, segment_bytes=512)
        payload = {'result': 'long tool output ' * 220}
        fields = dict(track='agent', kind='tool.finished', trajectory_id='fixture', run_id='run', payload=payload)
        old = store.append(**fields, observed_at='2026-01-01T00:00:03Z')
        with patch.object(store, '_index', side_effect=RuntimeError('interrupted')):
            with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                store.append(**fields, observed_at='2026-01-01T00:00:02Z')
        new = store.append(**fields, observed_at='2026-01-01T00:00:01Z')
        self.assertGreaterEqual(len(list((store.root / 'segments').glob('*.jsonl'))), 2)
        raw = list(store.events())
        self.assertEqual(len(raw), 3)
        self.assertEqual([raw[0]['event_id'], raw[-1]['event_id']], [new, old])
        self.assertEqual([store.resolve_payload(row) for row in raw], [payload] * 3)

        with patch('evolis.core.trajectory.log_segments.os.replace', side_effect=OSError('archive publish failed')):
            with self.assertRaisesRegex(OSError, 'archive publish failed'):
                store.compact()
        self.assertEqual(list(store.events()), raw)
        self.assertEqual(store.compact()[0], 3)
        self.assertEqual(store.compact(), (0, 0))
        self.assertFalse(store.log.exists())
        self.assertTrue(store.log.with_suffix('.jsonl.gz').is_file())
        self.assertEqual(list(store.events()), raw)
        store.index.unlink()
        self.assertEqual(list(store.events()), raw)
        self.assertEqual({row['event_id'] for row in store.published_events()}, {row['event_id'] for row in raw})

    def test_request_histories_share_redacted_elements_and_reduce_bytes(self):
        store = TrajectoryStore(self.store.root.parent)
        history = []
        expected = []
        full_snapshots = 0
        for i in range(18):
            history.append({'role': 'user', 'content': f'{i}: original\n' + '字' * 1500,
                            'api_key': 'do-not-store-this-secret'})
            safe_history = [{**entry, 'api_key': '[REDACTED]'} for entry in history]
            # Exercise both Hermes provider body shapes, order and repeated elements.
            key = 'messages' if i % 2 else 'input'
            other = {'type': 'input_text', 'text': 'keep\n  this content'}
            messages = [*history, other, history[0]]
            payload = {'request': {'method': 'POST', 'body': {key: messages, 'model': 'fixture'}},
                       'api_request_id': f'attempt-{i}'}
            store.append(track='agent', kind='llm.request', trajectory_id='s', payload=payload)
            clean = {'request': {'method': 'POST', 'body': {key: [*safe_history, other, safe_history[0]],
                                                          'model': 'fixture'}},
                     'api_request_id': f'attempt-{i}'}
            expected.append(clean)
            full_snapshots += len(json.dumps(clean, separators=(',', ':')).encode('ascii'))
            self.assertIs(payload['request']['body'][key], messages)  # no mutation of producer data
        actual = list(store.events())
        self.assertEqual([store.resolve_payload(event) for event in actual], expected)
        self.assertEqual([event['api_request_id'] for event in actual],
                         [f'attempt-{i}' for i in range(18)])
        blobs = list(store.blobs.glob('*.json'))
        self.assertEqual(len(blobs), 18 + 18 + 1)  # unique history entries, manifests, shared text item
        self.assertLess(4 * (sum(path.stat().st_size for path in blobs) + store.log.stat().st_size),
                        full_snapshots)
        for path in [*blobs, store.log, store.index]:
            self.assertNotIn(b'do-not-store-this-secret', path.read_bytes())

        ref = actual[-1]['payload_ref']
        manifest = json.loads((store.blobs / f'{ref["sha256"]}.json').read_bytes())
        element = manifest['histories'][0]['items'][0]['sha256']
        path = store.blobs / f'{element}.json'
        path.write_bytes(b' ' * path.stat().st_size)  # same length, different hash
        with self.assertRaisesRegex(ValueError, 'blob verification failed'):
            store.resolve_payload(actual[-1])
        path.unlink()
        with self.assertRaises(FileNotFoundError):
            store.resolve_payload(actual[-1])

    def test_legacy_log_and_v1_index_migrate_without_rewriting_payloads(self):
        store = self.store
        store.blobs.mkdir(parents=True)
        stamp = '2026-04-01T00:00:00.000000+00:00'
        base = dict(schema='evolis.trajectory/v1', track='agent', trajectory_id='s', run_id='r',
                    observed_at=stamp, usage=dict.fromkeys(TOKEN_FIELDS), duration_ms=None)
        raw = {'request': {'messages': ['a legacy whole request' * 100]}}
        blob = json.dumps(raw).encode()
        digest = sha256(blob).hexdigest()
        legacy_blob = store.blobs / f'{digest}.json'
        legacy_blob.write_bytes(blob)
        records = [dict(base, event_id='inline', kind='tool.finished', payload={'tool_call_id': 'legacy'}),
                   dict(base, event_id='externalized', kind='llm.request',
                        payload_ref={'sha256': digest, 'bytes': len(blob)})]
        lines = [(json.dumps(record) + '\n').encode() for record in records]
        store.log.write_bytes(b''.join(lines))
        with closing(sqlite3.connect(store.index)) as db, db:
            # The shipped v1 DB has user_version=0 and only dimensions and offsets.
            db.execute('CREATE TABLE events (event_id TEXT PRIMARY KEY, offset INTEGER NOT NULL UNIQUE, '
                       'end_offset INTEGER NOT NULL, observed_at TEXT NOT NULL, track TEXT, kind TEXT)')
            db.execute('INSERT INTO events VALUES (?, ?, ?, ?, ?, ?)',
                       ('inline', 0, len(lines[0]), stamp, 'agent', 'tool.finished'))
        with patch.object(store, '_read_blob', side_effect=AssertionError('migration hydrated payload')):
            metadata = list(store.metadata_events(run_id='r'))
        self.assertEqual([event['event_id'] for event in metadata], ['inline', 'externalized'])
        self.assertEqual(metadata[0]['tool_call_id'], 'legacy')
        self.assertEqual(list(store.events()), records)
        self.assertEqual(store.resolve_payload(records[-1]), raw)
        self.assertEqual(store.log.read_bytes(), b''.join(lines))
        self.assertEqual(legacy_blob.read_bytes(), blob)
        with closing(sqlite3.connect(store.index)) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(), (INDEX_VERSION,))
        newest = self.add('llm.usage', run_id='r', observed_at=stamp, usage={'input_tokens': 0},
                          duration_ms=0, payload={'api_request_id': 'retry'})
        store.index.unlink()
        rebuilt = list(store.metadata_events(run_id='r'))
        self.assertEqual([event['event_id'] for event in rebuilt], ['inline', 'externalized', newest])
        self.assertEqual(rebuilt[-1]['schema'], SCHEMA)
        self.assertEqual(rebuilt[-1]['api_request_id'], 'retry')
        self.assertEqual(rebuilt[-1]['duration_ms'], 0)
        self.assertEqual(rebuilt[-1]['usage']['input_tokens'], 0)
        self.assertIsNone(rebuilt[-1]['usage']['output_tokens'])

    def test_metadata_reads_only_sql_after_tail_replay(self):
        fields = {'observed_at': '2026-04-01T08:00:01+08:00', 'run_id': 'r', 'provider': 'p', 'model': 'm'}
        self.add('llm.usage', usage={'input_tokens': 10}, **fields)
        # Simulate an interruption after the event fsync but before SQLite commit.
        with patch.object(self.store, '_index', side_effect=RuntimeError('interrupted')):
            with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                self.add('tool.finished', outcome='ok', duration_ms=5, summary='token=sensitive',
                         payload={'tool_call_id': 'call', 'result': 'payload ' * 100}, **fields)
        window = {'run_id': 'r', 'start': '2026-04-01T00:00:01Z', 'end': '2026-04-01T00:00:02Z'}
        stats = summarize(self.store.events(**window), outcome_kind='tool.finished', group_by=('model',))
        # A synchronized index never deserializes old JSONL lines (inline or refs).
        with patch('evolis.trajectory.json.loads', side_effect=AssertionError('read JSONL or blob')):
            rows = list(self.store.metadata_events(**window))
            by_call = list(self.store.metadata_events(tool_call_id='call'))
        self.assertEqual(by_call, [rows[-1]])
        self.assertEqual(rows[-1]['summary'], 'token=[REDACTED]')
        self.assertNotIn('payload', rows[-1])
        self.assertNotIn('payload_ref', rows[-1])
        self.assertEqual(summarize(rows, outcome_kind='tool.finished', group_by=('model',)), stats)

    def test_index_rebuild_preserves_structured_metadata_of_externalized_events(self):
        eid = self.add('task.checkout', track='evolis', claim_id='claim-1',
                       fingerprints={'task': 'task@sha256:ab', 'guide': 'guide@sha256:cd'},
                       active_skills=('skill@sha256:ef',),
                       payload={'decision': {'action': 'revise', 'reason': 'original reason\n' * 50}})
        raw_event = next(self.store.events(event_id=eid))
        self.assertIn('payload_ref', raw_event)
        self.store.index.unlink()
        with patch.object(self.store, '_read_blob', side_effect=AssertionError('rebuild loaded payload')):
            event, = self.store.metadata_events(claim_id='claim-1')
        self.assertEqual(event['event_id'], eid)
        self.assertEqual(event['checkout_action'], 'revise')
        self.assertEqual(event['fingerprints'], raw_event['fingerprints'])
        self.assertEqual(event['active_skills'], ['skill@sha256:ef'])
        self.assertNotIn('payload_ref', event)
        with patch.object(self.store, '_read_blob', side_effect=AssertionError('summary loaded payload')):
            raw_stats = summarize([raw_event], outcome_kind='task.checkout',
                                  resolve_payload=self.store.resolve_payload)
            metadata_stats = summarize([event], outcome_kind='task.checkout')
        for result in (raw_stats, metadata_stats):
            self.assertEqual(result['rework_count'], 1)
            self.assertEqual(result['process_coverage']['known_checkout_actions'], 1)

    def test_failed_migration_leaves_legacy_sqlite_and_log_unchanged(self):
        store = self.store
        store.root.mkdir()
        record = b'{"schema":"future"}\n'
        store.log.write_bytes(record)
        with closing(sqlite3.connect(store.index)) as db, db:
            db.execute('CREATE TABLE events (event_id TEXT PRIMARY KEY)')
            db.execute('INSERT INTO events VALUES (?)', ('old',))
            db.execute('PRAGMA user_version = 1')
        with self.assertRaisesRegex(ValueError, 'unsupported trajectory event schema'):
            list(store.metadata_events())
        with closing(sqlite3.connect(store.index)) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(), (1,))
            self.assertEqual(db.execute('SELECT * FROM events').fetchall(), [('old',)])
        self.assertEqual(store.log.read_bytes(), record)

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
