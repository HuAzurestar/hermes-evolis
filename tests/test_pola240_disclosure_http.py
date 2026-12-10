"""Production loopback routing for progressive disclosure and explicit byte windows."""

import json
from unittest.mock import patch

from test_dashboard_discovery import DashboardHTTPCase
from test_pola240_disclosure import _PAYLOAD, _attach

from evolis.contracts.dashboard_disclosure import MAX_MILESTONE_BYTES
from evolis.contracts.dashboard_rollups import DAILY_MEDIA, RUN_LITE_MEDIA
from evolis.storage.blob_store import ProfileBlobStore


class DisclosureHTTPTests(DashboardHTTPCase):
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
