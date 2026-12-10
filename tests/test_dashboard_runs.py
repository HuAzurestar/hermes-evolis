from contextlib import contextmanager
from legacy_block_fixture import legacy_block
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit
from urllib.request import urlopen
from uuid import UUID

from evolis.checkout import BUILTIN_ACCEPTANCE, Checkout
from evolis.dashboard import DashboardServer
from evolis.query import Queries
from evolis.run_events import record_hook
from evolis.run_store import _publish
from evolis.session_binding import Caller, SessionBinding
from evolis.trajectory import TrajectoryStore
from evolis.workflow import CapabilityRegistry
import test_workspace


@contextmanager
def serving(root=None, **kwargs):
    with DashboardServer(0, root, **kwargs) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01})
        thread.start()
        try:
            yield server.url
        finally:
            server.shutdown()
            thread.join()


class DashboardRunTests(unittest.TestCase):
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
            'title: Check\nguide: Read only\ntools: []\nacceptance: []\n', encoding='utf-8')
        self.binding = SessionBinding(self.root)
        self.registry = CapabilityRegistry({}, BUILTIN_ACCEPTANCE)
        self.checkout = Checkout(self.binding, BUILTIN_ACCEPTANCE)

    @staticmethod
    def get(url, path):
        with urlopen(url + path, timeout=5) as response:
            return response.read().decode('utf-8')

    def create(self, serial):
        actor = Caller(f'session-{serial}', f'route-{serial}')
        run = self.binding.run(actor, {'workflow_name': 'demo'}, self.registry)['run_id']
        return actor, run

    def test_narrative_and_rsi_round_trip_through_http(self):
        actor, run = self.create(0)
        self.assertTrue(self.checkout.submit(actor, 'A', 'claim')['accepted'])
        store = TrajectoryStore(self.root)
        event = store.append(track='agent', kind='tool.finished', trajectory_id='local', run_id=run,
                             task='A@fixture', payload={'label': 'rendered-inline'})
        base = f'/runs/{run}'
        task = base + '/tasks/A'
        with serving(self.root) as url:
            narrative = self.get(url, base)
            self.assertIn('id="narrative-timeline"', narrative)
            self.assertNotIn('rendered-inline', narrative)
            self.assertIn('rendered-inline', self.get(url, base + '?narrative_raw=' + event))
            html = self.get(url, task)
            form_token = re.search(r'name="token" value="([^"]+)"', html)
            assert form_token is not None
            token = form_token[1]
            conn = HTTPConnection(urlsplit(url).netloc, timeout=5)
            self.addCleanup(conn.close)

            def send(method, path, *, body=None, headers=None):
                conn.request(method, path, body=body, headers=headers or {})
                response = conn.getresponse()
                return response.status, dict(response.getheaders()), response.read()

            headers = {'Origin': url, 'Content-Type': 'application/x-www-form-urlencoded'}
            valid = urlencode({'token': token, 'label': 'ui_quality', 'note': 'fixture feedback'})
            invalid = urlencode({'token': 'invalid', 'label': 'ui_quality'})
            self.assertEqual(send('POST', task + '/rsi/feedback', body=invalid, headers=headers)[0], 403)
            status, reply_headers, _ = send('POST', task + '/rsi/feedback', body=valid, headers=headers)
            self.assertEqual(status, 303)
            self.assertEqual(reply_headers['Location'], task + '#rsi-feedback')
            self.assertIn('fixture feedback', self.get(url, task))
            self.assertNotIn('fixture feedback', self.get(url, base))
            self.assertEqual(send('GET', base + '/rsi/benchmark')[0], 200)
            status, reply_headers, data = send('GET', base + '/rsi/benchmark?selection=run&download=1')
            self.assertEqual(status, 200)
            self.assertIn('attachment;', reply_headers['Content-Disposition'])
            self.assertIn('cases', json.loads(data))
            self.assertNotIn(b'rendered-inline', data)
        with serving(self.root, platform_preview=True) as url:
            self.assertNotIn('Save feedback', self.get(url, task))

    def test_rsi_profile_and_task_names_do_not_intercept_other_routes(self):
        profile = self.root / 'profiles' / 'rsi'
        profile.mkdir(parents=True)
        (profile / 'config.yaml').write_text('{}', encoding='utf-8')
        path = self.root / 'workflow/demo.yaml'
        path.write_text(path.read_text(encoding='utf-8').replace('id: A', 'id: rsi').replace('[A]', '[rsi]'),
                        encoding='utf-8')
        actor, run = self.create(0)
        self.assertTrue(self.checkout.submit(actor, 'rsi', 'claim')['accepted'])
        evidence = self.root / 'evolis' / 'evidence' / run
        evidence.mkdir(parents=True, exist_ok=True)
        (evidence / 'report.txt').write_text('Test evidence for RSI-named task', encoding='utf-8')
        self.assertTrue(self.checkout.submit(actor, 'rsi', 'success', evidence={
            'report': {'kind': 'file', 'ref': 'report.txt'},
        })['accepted'])
        with serving(data_root=self.root) as url:
            for route in ('runs', 'platform-preview', 'trajectory'):
                self.assertTrue(self.get(url, '/p/rsi/' + route))
            page = self.get(url, f'/p/default/runs/{run}/tasks/rsi/evidence/report')
            self.assertIn('Test evidence for RSI-named task', page)

    def test_corrupt_trajectory_preserves_run_and_task_pages(self):
        _, run = self.create(0)
        store = TrajectoryStore(self.root)
        store.append(track='agent', kind='tool.finished', trajectory_id='local', run_id=run)
        store.index.write_bytes(b'not a database')
        with serving(self.root) as url:
            for suffix in ('', '/tasks/A'):
                page = self.get(url, f'/runs/{run}{suffix}')
                self.assertIn('Feedback records are unavailable.', page)
                self.assertIn('<dt>State</dt>', page)
                self.assertNotIn('Save feedback', page)

    def test_blocked_run_summary_is_above_filtered_timeline(self):
        actor, run = self.create(0)
        self.checkout.submit(actor, 'A', 'claim')
        result = legacy_block(self.binding.store, run, 'A', 'blocked', metadata={'reason': 'Need <fixture> confirmation'})
        self.assertTrue(result['accepted'])
        with serving(self.root, platform_preview=True) as url:
            path = f'/runs/{run}'
            result = self.get(url, path + '?source=hermes')
            marker = 'class="run-summary wait"'
            summary = result.split(marker, 1)[1].split('</section>', 1)[0]
            self.assertIn(f'href="{path}/tasks/A"', summary)
            self.assertIn('Need &lt;fixture&gt; confirmation', summary)
            self.assertIn('A · blocked · R → B · r2', summary)
            self.assertLess(result.index(marker), result.index('id="timeline"'))
            self.assertLess(result.index('<h2>步骤进度</h2>'), result.index('<summary>运行元数据</summary>'))
            self.assertIn('<details class="drawer-items"><summary>运行列表 · 1</summary>', result)
            self.assertIn(f'href="{path}" aria-current="page"', result)
            self.assertIn('No matching events recorded.', result)

    def test_stalled_notice_and_timeline_follow_committed_clear(self):
        actor, run = self.create(0)
        self.assertTrue(self.checkout.submit(actor, 'A', 'claim')['accepted'])
        store = self.binding.store
        snapshot = store.read(run)
        scope = {'task_name': 'A', **snapshot['control']['claims']['A']}
        alert = dict(task_name='A', consecutive_idle_turns=2, fingerprint='a' * 64,
                     timestamp='2026-11-30T12:34:56+00:00')
        current = store.commit(run, expected_revision=snapshot['revision'], task_states={},
                               decision=dict(kind='stalled_alert', stalled_alert=alert, **scope))
        path = f'/p/default/runs/{run}'
        marker = 'id="stalled-title"'
        with serving(data_root=self.root) as url:
            page = self.get(url, path)
            self.assertLess(page.index(marker), page.index('id="run-summary-title"'))
            self.assertEqual(page.split('id="narrative-timeline"', 1)[1].count('<strong>Run stalled</strong>'), 1)
            notice = page.split(marker, 1)[1].split('</section>', 1)[0]
            self.assertIn(f'href="{path}/tasks/A"', notice)
            self.assertIn('2 consecutive idle turns', notice)
            self.assertIn('2026-11-30 12:34:56.000 UTC', notice)
            self.assertIn('controlling Hermes TUI session', notice)
            self.assertIn('send a message to continue', notice)
            self.assertNotIn('approval form', notice)
            self.assertNotIn('<form', notice)
            legacy = self.get(url, path + '?type=stalled_alert')
            self.assertIn('<strong>Run stalled</strong>', legacy)
            self.assertIn('<strong>Run stalled</strong>', self.get(url, path + '/tasks/A'))

            store.commit(run, expected_revision=current['revision'], task_states={},
                         decision=dict(kind='stalled_alert_cleared', **scope))
            page = self.get(url, path)
            self.assertNotIn(marker, page)
            narrative = page.split('id="narrative-timeline"', 1)[1]
            self.assertEqual(narrative.count('<strong>Run stalled</strong>'), 1)
            self.assertEqual(narrative.count('<strong>Stalled alert cleared</strong>'), 1)
            legacy = self.get(url, path + '?type=stalled_alert')
            self.assertIn('<strong>Run stalled</strong>', legacy)
            self.assertNotIn('<strong>Stalled alert cleared</strong>', legacy)

    def heat_stall(self):
        actor, run = self.create(0)
        self.assertTrue(self.checkout.submit(actor, 'A', 'claim')['accepted'])
        store = self.binding.store
        snapshot = store.read(run)
        alert = dict(task_name='A', consecutive_idle_turns=2, timestamp='2026-11-30T12:34:56+00:00',
                     reason='heat_approval_not_requested')
        scope = {'task_name': 'A', **snapshot['control']['claims']['A']}
        current = store.commit(run, expected_revision=snapshot['revision'], task_states={},
                               decision=dict(kind='stalled_alert', stalled_alert=alert, **scope))
        return store, run, current, scope

    def test_heat_stall_is_visible_with_read_only_recovery(self):
        store, run, current, scope = self.heat_stall()
        reason = 'Heat-test merge approval has not been requested.'
        path = f'/p/default/runs/{run}'
        with serving(data_root=self.root) as url:
            listing = self.get(url, '/p/default/runs?state=R')
            row = listing.split('class="run-row"', 1)[1].split('</article>', 1)[0]
            self.assertIn('State: Stalled', row)
            self.assertIn(reason, row)
            self.assertIn(f'href="{path}?state=R"', row)
            self.assertIn('<span class="status wait">Stalled</span>', listing)

        # Explicit preview mode is read-only; it must still show recovery guidance.
        with serving(self.root, platform_preview=True) as url:
            page = self.get(url, f'/runs/{run}?state=R')
            notice = page.split('id="stalled-title"', 1)[1].split('</section>', 1)[0]
            self.assertIn('<span class="status wait">Stalled</span>', page)
            self.assertIn(reason, notice)
            self.assertIn('open the required approval form', notice)
            self.assertIn('resuming the session does not approve the merge', notice)
            self.assertIn('hermes --profile default chat --resume session-0', notice)
            self.assertIn(f'href="/runs/{run}/tasks/A?state=R"', notice)
            self.assertNotIn('<form', notice)
            self.assertNotIn('heat_approval_not_requested', page)
            self.assertEqual(store.read(run), current)

        store.commit(run, expected_revision=current['revision'], task_states={},
                     decision=dict(kind='stalled_alert_cleared', **scope))
        with serving(data_root=self.root) as url:
            listing = self.get(url, '/p/default/runs?state=R')
            self.assertIn('State: 执行暂停（无活跃租约）', listing)
            self.assertNotIn(reason, listing)
            page = self.get(url, path)
            self.assertNotIn('id="stalled-title"', page)
            self.assertNotIn('chat --resume session-0', page)

    @unittest.skipUnless(os.environ.get('EVOLIS_TEST_BROWSER') == '1', 'set EVOLIS_TEST_BROWSER=1 for browser tests')
    def test_browser_follows_stalled_recovery_task_link(self):
        from playwright.sync_api import sync_playwright

        store, run, current, _ = self.heat_stall()
        with serving(data_root=self.root) as url, sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            for width in (1280, 390):
                with self.subTest(width=width):
                    page = browser.new_page(viewport={'width': width, 'height': 800})
                    page.goto(url + '/p/default/runs?state=R')
                    row = page.locator('article.run-row')
                    self.assertIn('State: Stalled', row.inner_text())
                    row.get_by_role('link', name='demo').click()
                    notice = page.get_by_role('region', name='Run stalled')
                    self.assertIn('hermes --profile default chat --resume session-0', notice.inner_text())
                    notice.get_by_role('link', name='A', exact=True).click()
                    self.assertEqual(page.url, f'{url}/p/default/runs/{run}/tasks/A?state=R')
                    page.get_by_role('link', name='Back to Runs').click()
                    self.assertEqual(page.get_by_label('State', exact=True).input_value(), 'R')
                    page.close()
            browser.close()
        self.assertEqual(store.read(run), current)

    def test_timeline_pages_filter_and_preserve_records(self):
        actor, run = self.create(0)
        self.checkout.submit(actor, 'A', 'claim')
        for serial in range(29):
            record_hook(self.binding, actor, {'hook': 'pre_tool_call', 'tool_call_id': f'call-{serial:02}'})
        self.checkout.submit(actor, 'A', 'success')
        self.checkout.submit(actor, 'B', 'claim')
        before = {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        path = f'/runs/{run}'
        with serving(self.root) as url:
            first = self.get(url, path + '?view=legacy')
            self.assertIn('Showing 1–25 of 33 events', first)
            self.assertEqual(first.count('class="event-summary"'), 25)
            self.assertIn('Jump to latest', first)
            last = self.get(url, path + '?page=latest')
            self.assertIn('Showing 26–33 of 33 events', last)
            hooks = re.findall(r'<dt>Call ID</dt><dd>(call-\d+)</dd>', first + last)
            self.assertEqual(hooks, [f'call-{i:02}' for i in range(29)])
            checkout = self.get(url, path + '?source=evolis&type=checkout&task=B')
            self.assertIn('Showing 1–1 of 1 events', checkout)
            self.assertIn('claim · P → R', checkout)
            self.assertIn('1 recorded · latest revision 2', checkout)  # Milestones ignore filters.
            self.assertNotIn('call-28', checkout)
            self.assertIn('No matching events recorded.', self.get(url, path + '?source=hermes&task=B'))
            task = self.get(url, path + '/tasks/A?source=hermes&type=hook%3Apre_tool_call&page=latest')
            self.assertIn('Showing 26–29 of 29 events', task)
            self.assertIn('call-28', task)
            self.assertIn('Jump to timeline', task)
        self.assertEqual({p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}, before)

    def test_runs_order_uses_creation_time_and_exact_search(self):
        # Fix UUID ordering opposite to creation ordering, including the undated Run.
        with patch('evolis.run_store.uuid4', side_effect=[UUID(int=i) for i in (3, 2, 1)]):
            _, older = self.create(1)
            _, newest = self.create(2)
            _, legacy = self.create(3)
        store = self.binding.store
        old_snapshot = store.read(legacy)
        old_snapshot.pop('created_at', None)
        _publish(store._path(legacy), old_snapshot)
        with serving(self.root) as url:
            page = self.get(url, '/runs?q=demo&state=P')
            row_links = r'<article class="run-row"><h2><a href="/runs/([0-9a-f]{32})(?:\?[^"]*)?"'
            self.assertEqual(re.findall(row_links, page), [newest, older, legacy])
            self.assertEqual(page.count('Created: <time datetime='), 2)
            self.assertIn('Created: Unknown — not recorded', page)
            self.assertEqual(re.findall(row_links, self.get(url, f'/runs?q={older}')), [older])
            self.assertIn('No matching Runs.', self.get(url, f'/runs?q={older[:-1]}'))
        self.assertGreater(store.read(newest)['created_at'], store.read(older)['created_at'])
        self.assertIsNone(Queries(self.root).run_show(legacy)['created_at'])

    def test_hook_navigation_only_for_profile_server(self):
        for profile in (self.root, None):
            with serving(profile) as url:
                page = self.get(url, '/requests')
                self.assertIn('Events (0)', page)
                self.assertEqual('href="/runs"' in page, profile is not None)
                if profile is not None:
                    self.assertIn('Evolis Runs', self.get(url, '/runs'))

    def test_filters_include_committed_tool_events_without_exposing_raw_result(self):
        fixture = test_workspace.WorkspaceTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        run = fixture.create()
        checkout = Checkout(fixture.service, {})
        self.assertTrue(checkout.submit(fixture.main, 'a', 'claim')['accepted'])
        marker = 'private-result-only.txt'
        (Path(run['workspace']['worktree']) / marker).write_text('private', encoding='utf-8')
        call = fixture.dispatch()
        self.assertIn(marker, call['status'])
        record_hook(fixture.service, fixture.main, {'hook': 'post_llm_call', 'turn_id': 'separate-host-hook'})
        path = f"/runs/{run['run_id']}"
        with serving(fixture.profile) as url:
            html = self.get(url, path + '?source=evolis&type=task_tool_finished&task=a')
            self.assertIn('Showing 1–1 of 1 events', html)
            self.assertIn('Task tool finished', html)
            self.assertIn(f"<dt>Call ID</dt><dd>{call['call_id']}</dd>", html)
            self.assertIn('<dt>Tool outcome</dt><dd>ok</dd>', html)
            self.assertNotIn(marker, html)
            self.assertNotIn('separate-host-hook', html)
