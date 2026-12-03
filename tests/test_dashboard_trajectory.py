from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from evolis.trajectory import TrajectoryStore
from test_dashboard_runs import serving


class DashboardTrajectoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = TrajectoryStore(self.root, blob_threshold=240)

    def add(self, kind, track='agent', **fields):
        return self.store.append(track=track, kind=kind, trajectory_id='journey & 1', **fields)

    @staticmethod
    def get(url, path, **headers):
        with urlopen(Request(url + path, headers=headers), timeout=5) as response:
            return response.read().decode('utf-8')

    def assert_status(self, status, url, path, **headers):
        with self.assertRaises(HTTPError) as caught:
            self.get(url, path, **headers)
        with caught.exception as response:
            self.assertEqual(response.code, status)

    def test_corrupt_sqlite_index_returns_http_error_page(self):
        self.add('turn.started')
        self.store.index.write_bytes(b'not a database')
        with serving(self.root) as url:
            with self.assertRaises(HTTPError) as caught:
                self.get(url, '/trajectory')
            with caught.exception as response:
                self.assertEqual(response.code, 500)
                self.assertIn(b'Could not read records', response.read())

    def test_missing_log_and_unconfigured_viewer(self):
        with serving(self.root) as url:
            self.assertIn('href="/trajectory"', self.get(url, '/runs'))
            self.assertIn('No trajectory events recorded.', self.get(url, '/trajectory'))
            self.assertIn('No matching trajectory events.', self.get(url, '/trajectory?run_id=unknown'))
            self.assert_status(404, url, '/trajectory/invalid')
            self.assert_status(404, url, '/trajectory/' + 'a' * 32)
        self.assertFalse(self.store.root.exists())
        with serving() as url:
            self.assert_status(404, url, '/trajectory')

    def test_timeline_shows_summaries_and_tags_without_raw_payloads(self):
        later = self.add('task.finished', track='evolis', task='verify@main', outcome='ok', run_id='run-1',
                         observed_at='2026-04-01T00:00:01Z', payload={'result': 'inline-raw-marker'})
        earlier = self.add('tool.finished', tool='validate@v1', summary='Checked <draft> & passed',
                           outcome='ok', duration_ms=0, usage={'input_tokens': 0},
                           observed_at='2026-04-01T08:00:00+08:00', payload='blob-raw-marker' * 300)
        self.add('llm.usage', usage={'output_tokens': 4}, observed_at='2026-04-01T00:00:01Z')
        before = self.store.log.read_bytes()
        with serving(self.root) as url:
            with patch.object(TrajectoryStore, 'resolve_payload', side_effect=AssertionError('payload loaded')):
                html = self.get(url, '/trajectory')
            events = html.split('id="insights-events"', 1)[1]
            self.assertLess(events.index('LLM usage'), events.index('Task finished'))
            self.assertLess(events.index('Task finished'), events.index('Tool finished'))
            for value in ('>Agent<', '>Evolis<', '2026-04-01 00:00:00.000 UTC', 'Outcome: ok', '0 ms',
                          'Checked &lt;draft&gt; &amp; passed', 'Tool: validate@v1', 'Task: verify@main',
                          'Run ID: run-1', 'Input tokens: 0', 'Output tokens: 4', f'/trajectory/{earlier}'):
                self.assertIn(value, html)
            for value in ('inline-raw-marker', 'blob-raw-marker', 'payload_ref', 'Cache read tokens', '<draft>'):
                self.assertNotIn(value, events)
            filtered = self.get(url, '/trajectory?track=evolis&run_id=run-1&kind=task.finished')
            self.assertIn(f'/trajectory/{later}', filtered)
            self.assertNotIn('Tool finished', filtered)
        self.assertEqual(self.store.log.read_bytes(), before)

    def test_pagination_preserves_filters_and_back_link(self):
        for _ in range(26):
            self.add('tool.started')
        last = self.add('turn.finished')
        self.add('task.finished', track='evolis')
        query = '?track=agent&trajectory_id=journey+%26+1'
        html_query = query.replace('&', '&amp;')
        with serving(self.root) as url:
            first = self.get(url, '/trajectory' + query)
            self.assertEqual(first.count('View raw detail'), 25)
            self.assertIn(f'href="/trajectory{html_query}&amp;page=2"', first)
            second = self.get(url, '/trajectory' + query + '&page=2')
            self.assertIn('Showing events 26–27', second)
            self.assertNotIn('Task finished', second)
            self.assertIn(f'href="/trajectory/{last}{html_query}&amp;view=insights"', first)
            self.assertNotIn(f'/trajectory/{last}', second)
            detail = self.get(url, f'/trajectory/{last}' + query + '&view=insights')
            self.assertIn(f'href="/trajectory{html_query}"', detail)
            self.assertIn('No events on this page.', self.get(url, '/trajectory' + query + '&page=3'))

    def test_raw_detail_escapes_inline_and_full_verified_blob(self):
        inline = self.add('tool.finished', payload={'message': '<script>bad()</script>', 'password': 'example-password'})
        content = '汉字 <div> & "quoted"\n  ' + 'x' * 65_536 + 'end-of-blob'
        blob = self.add('tool.finished', payload={'message': content})
        with serving(self.root) as url:
            detail = self.get(url, f'/trajectory/{inline}')
            self.assertIn('Raw trajectory event', detail)
            self.assertIn('&lt;script&gt;bad()&lt;/script&gt;', detail)
            self.assertIn('[REDACTED]', detail)
            self.assertNotIn('example-password', detail)
            self.assertNotIn('<script>', detail)
            request = Request(url + f'/trajectory/{blob}')
            with urlopen(request, timeout=5) as response:
                self.assertEqual(response.headers['Cache-Control'], 'no-store')
                detail = response.read().decode('utf-8')
            self.assertIn('Stored payload', detail)
            self.assertIn('汉字 &lt;div&gt; &amp;', detail)
            self.assertIn('end-of-blob', detail)
            self.assertNotIn('<div> &', detail)
            next(self.store.blobs.glob('*.json')).write_text('"not the recorded content"', encoding='utf-8')
            detail = self.get(url, f'/trajectory/{blob}')
            self.assertIn('failed verification', detail)
            self.assertIn('Event envelope', detail)
            self.assertNotIn('not the recorded content', detail)

    def test_profile_scope_and_cross_site_requests(self):
        profile = self.root / 'profiles' / 'child'
        profile.mkdir(parents=True)
        (profile / 'config.yaml').touch()
        event = TrajectoryStore(profile).append(kind='turn.finished', track='agent', trajectory_id='child-only',
                                                payload={'private': 'profile-only-text'})
        self.add('task.finished', track='evolis')
        with serving(data_root=self.root, initial_profile='child') as url:
            self.assertIn('href="/p/child/trajectory"', self.get(url, '/'))
            child = self.get(url, '/p/child/trajectory')
            self.assertIn('child-only', child)
            self.assertNotIn('journey', child)
            self.assertIn('href="/p/default/trajectory"', child)
            self.assertIn('profile-only-text', self.get(url, f'/p/child/trajectory/{event}'))
            self.assert_status(404, url, f'/p/default/trajectory/{event}')
            self.assert_status(403, url, f'/p/child/trajectory/{event}', **{'Sec-Fetch-Site': 'same-site'})
            self.assert_status(403, url, '/trajectory', **{'Sec-Fetch-Site': 'cross-site'})
            self.assertNotIn('profile-only-text', self.get(url, '/requests'))
