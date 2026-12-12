"""Production loopback routing for progressive disclosure and explicit byte windows."""

import json
import os
import sqlite3
from contextlib import closing
from time import monotonic, sleep, time
from unittest.mock import patch

from test_dashboard_discovery import DashboardHTTPCase
from test_pola240_disclosure import _PAYLOAD, _attach

from evolis.contracts.dashboard_disclosure import MAX_MILESTONE_BYTES
from evolis.contracts.dashboard_rollups import DAILY_MEDIA, RUN_LITE_MEDIA
from evolis.core.checkout import Checkout
from evolis.core.interaction import begin_interaction
from evolis.core.session_binding import Caller, SessionBinding
from evolis.core.workflow import CapabilityRegistry
from evolis.storage.blob_store import ProfileBlobStore


class DisclosureHTTPTests(DashboardHTTPCase):
    def test_workbench_pages_ten_committed_runs_without_full_list_or_gateway_attach(self):
        profile = self.root / 'profiles' / 'evolis'
        workflow = profile / 'workflow' / 'demo.yaml'
        workflow.with_name('workbench.yaml').write_text(workflow.read_text().replace('id: demo', 'id: workbench'))
        binding = SessionBinding(profile)
        expected = {}
        with closing(sqlite3.connect(profile / 'state.db')) as host, host:
            host.execute('CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, end_reason TEXT, '
                         'chat_id TEXT, parent_session_id TEXT)')
            host.execute('CREATE TABLE session_turn_leases (conversation_id TEXT PRIMARY KEY, holder TEXT, expires_at REAL)')
            modes = ('ready', 'active', 'foreign', 'idle', 'closed', 'paused', 'cancelled', 'completed', 'input', 'expired')
            for i, mode in enumerate(modes):
                sid = f'local-{i:064x}'
                caller = Caller(sid, f'agent:evolis:local:dm:{i}')
                run_id = binding.run(caller, {'workflow_name': 'workbench'}, CapabilityRegistry({}, {}))['run_id']
                expected[mode] = run_id
                host.execute('INSERT INTO sessions VALUES (?, ?, ?, ?, NULL)', (
                    sid, 'foreign' if mode == 'foreign' else 'desktop', 'cli_close' if mode == 'closed' else None, sid))
                if mode in ('active', 'foreign', 'expired'):
                    host.execute('INSERT INTO session_turn_leases VALUES (?, ?, ?)', (
                        sid, f'pid={os.getpid()}:private-marker', time() + (60 if mode != 'expired' else -1)))
                if mode == 'ready':
                    continue
                checkout = Checkout(binding, {})
                self.assertTrue(checkout.submit(caller, 'A', 'claim')['accepted'])
                snap = binding.store.read(run_id)
                if mode == 'paused':
                    binding.store.set_execution(run_id, allowed=False, expected_revision=snap['revision'])
                elif mode == 'cancelled':
                    binding.store.cancel(run_id, expected_revision=snap['revision'])
                elif mode == 'completed':
                    self.assertTrue(checkout.submit(caller, 'A', 'success')['accepted'])
                elif mode == 'input':
                    begin_interaction(binding.store, run_id, expected_revision=snap['revision'], task_name='A',
                                      claim_id=snap['control']['claims']['A']['claim_id'], turn_id='fixture',
                                      call_id='fixture', reason='Structured input', mode='question',
                                      questions=[dict(question='What next?', kind='text_input')])

        from evolis.adapters.hermes import gateway_bridge
        from evolis.core.query import Queries

        route = '/api/v1/profiles/evolis/runs?view=workbench&workflow_id=workbench&limit=3'
        with (patch.object(Queries, 'run_list', side_effect=AssertionError('full list read')),
              patch.object(gateway_bridge, '_channel', side_effect=AssertionError('Gateway attachment from list'))):
            deadline = monotonic() + 8
            while True:
                status, _, body = self.get(route)
                self.assertEqual(status, 200)
                page = json.loads(body)
                if page['complete'] and page['total'] == len(expected):
                    break
                self.assertLess(monotonic(), deadline, page)
                sleep(.05)
            items = {}
            while True:
                self.assertLessEqual(len(page['items']), 3)
                for item in page['items']:
                    self.assertNotIn(item['run_id'], items)
                    items[item['run_id']] = item
                    self.assertNotIn('private-marker', json.dumps(item))
                if not (cursor := page['next_cursor']):
                    break
                status, _, body = self.get(route + '&cursor=' + cursor)
                self.assertEqual(status, 200)
                page = json.loads(body)
            self.assertEqual(set(items), set(expected.values()))
            reasons = {mode: items[run_id]['execution_reason'] for mode, run_id in expected.items()}
            self.assertEqual(reasons, {
                'ready': 'task_not_claimed', 'active': 'execution_lease', 'foreign': 'host_degraded',
                'idle': 'no_execution_lease', 'closed': 'host_dead', 'paused': 'operator_paused',
                'cancelled': 'cancelled', 'completed': 'completed', 'input': 'blocked', 'expired': 'no_execution_lease',
            })
            foreign = items[expected['foreign']]
            self.assertEqual(foreign['observation_reason'], 'session_not_local')
            self.assertIsNone(foreign['execution_observed_until'])
            self.assertEqual(items[expected['input']]['interaction_kind'], 'input')
            code, _, body = self.get('/api/v1/profiles/evolis/runs/' + expected['foreign'])
            self.assertEqual(code, 200)
            detail = json.loads(body)
            for field in ('revision', 'workflow_id', 'execution_state', 'execution_reason', 'observation_reason', 'host_kind'):
                self.assertEqual(detail[field], foreign[field], field)

    def test_large_object_is_only_opened_by_explicit_l3_request(self):
        profile = self.root / 'profiles' / 'evolis'
        digest = _attach(profile, self.run_id, _PAYLOAD)
        runs = '/api/v1/profiles/evolis/runs'
        detail = f'{runs}/{self.run_id}'
        blob = f'{detail}/blobs/{digest}'
        original = profile / 'evolis' / 'blobs' / digest[:2] / digest
        self.assertGreater(original.stat().st_size, 10 * 1024 * 1024)
        with patch.object(ProfileBlobStore, 'open_original', side_effect=AssertionError('original read without L3')):
            for route in (runs + '?view=lite', detail + '/summary', detail + '/milestones?stage=claim', blob + '/preview'):
                with self.subTest(route=route):
                    status, headers, body = self.get(route)
                    self.assertEqual(status, 200)
                    self.assertLessEqual(len(body), MAX_MILESTONE_BYTES)
                    self.assertNotIn(_PAYLOAD[:128], body)
                    if route.endswith('?view=lite'):
                        self.assertEqual(headers['Content-Type'], RUN_LITE_MEDIA)
                    if route.endswith('/summary'):
                        ref, = json.loads(body)['blobs']
                        self.assertEqual((ref['blob_id'], ref['byte_size']), (digest, len(_PAYLOAD)))
                        self.assertIsNone(ref['preview_head'])
                    if route.endswith('/preview'):
                        self.assertFalse(json.loads(body)['available'])
            self.assertEqual(self.get(blob + '/content', {'Range': 'bytes=31-61'})[0], 403)

        status, headers, body = self.get(blob + '/content', {
            'X-Evolis-Blob-Action': 'download', 'Range': 'bytes=31-61',
        })
        self.assertEqual((status, headers['Content-Range']), (206, f'bytes 31-61/{len(_PAYLOAD)}'))
        self.assertEqual(body, _PAYLOAD[31:62])

    def test_insights_json_projection_matches_the_content_type_in_openapi(self):
        route = '/api/v1/profiles/evolis/insights?window=7d&dim=task&workflow_id=demo'
        status, headers, body = self.get(route)
        self.assertEqual((status, headers['Content-Type']), (200, DAILY_MEDIA))
        self.assertEqual(json.loads(body)['dimension'], 'task')
