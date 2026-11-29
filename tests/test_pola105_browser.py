"""POLA-105 click-throughs; opt in with EVOLIS_TEST_BROWSER=1 and Playwright Chromium."""

from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from urllib.parse import parse_qs, urlsplit

from evolis.checkout import BUILTIN_ACCEPTANCE, Checkout
from evolis.session_binding import Caller, SessionBinding
from evolis.trajectory import TrajectoryStore
from evolis.workflow import CapabilityRegistry
from test_dashboard_runs import serving


SCOPE = '/p/default'
TOOL_SUMMARY = 'Polished the fixture output'
PAYLOAD_MARKER = 'Fixture detail <not markup>'
SECRET = 'synthetic-password-pola105'
FEEDBACK = 'Synthetic browser feedback for POLA-105'
OLDER = 'Browser comparison baseline'
NEWER = 'Browser comparison candidate'
UNRELATED = 'Independent session observation'


@unittest.skipUnless(os.environ.get('EVOLIS_TEST_BROWSER') == '1',
                     'set EVOLIS_TEST_BROWSER=1 for browser tests')
class Pola105BrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import expect, sync_playwright

        cls.expect = staticmethod(expect)
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        playwright = stack.enter_context(sync_playwright())
        cls.browser = stack.enter_context(playwright.chromium.launch())

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(TemporaryDirectory()))
        (root / 'workflow').mkdir()
        (root / 'task').mkdir()
        (root / 'workflow/browser-demo.yaml').write_text(
            'schema: evolis.workflow/v1\nid: browser-demo\ntasks: '
            '[{id: check, uses: check, rely: []}]\n', encoding='utf-8')
        (root / 'task/check.yaml').write_text(
            'title: Check output\nguide: Read only\ntools: []\nacceptance: []\n'
            'checkout:\n  fail:\n    evidence: {failure_report: file}\n'
            '    methods: [{method: evolis.nonzero_exit}]\n', encoding='utf-8')
        binding = SessionBinding(root)
        actor = Caller('browser-session', 'browser-route')
        registry = CapabilityRegistry({}, BUILTIN_ACCEPTANCE)
        self.run_id = binding.run(actor, {'workflow_name': 'browser-demo'}, registry)['run_id']
        self.run_path = f'{SCOPE}/runs/{self.run_id}'
        checkout = Checkout(binding, BUILTIN_ACCEPTANCE)
        self.assertTrue(checkout.submit(actor, 'check', 'claim')['accepted'])
        # A real failed Checkout makes the browser's benchmark download link available.
        evidence = root / 'evolis' / 'evidence' / self.run_id
        evidence.mkdir(parents=True)
        (evidence / 'failure.json').write_text('{"exit_code": 2}', encoding='utf-8')
        self.assertTrue(checkout.submit(actor, 'check', 'fail', evidence={
            'failure_report': {'kind': 'file', 'ref': 'failure.json'},
        })['accepted'])

        store = TrajectoryStore(root, blob_threshold=128)
        common = dict(track='agent', trajectory_id='fixture-trajectory', run_id=self.run_id,
                      session_id='browser-session', turn_id='fixture-turn', task='check@fixture')
        store.append(kind='tool.started', tool='inspect', summary='Started fixture inspection',
                     observed_at='2026-01-01T00:00:00Z', **common)
        self.tool_event = store.append(
            kind='tool.finished', tool='inspect', summary=TOOL_SUMMARY, duration_ms=0,
            payload={'password': SECRET, 'result': PAYLOAD_MARKER + ' ' + 'x' * 180},
            observed_at='2026-01-01T00:00:01Z', **common)
        store.append(kind='turn.finished', summary=OLDER, workflow='browser-demo@v1',
                     provider='fixture', model='small', outcome='error', error_kind='fixture_error',
                     duration_ms=100, observed_at='2026-01-01T00:00:02Z', **common)
        store.append(kind='turn.finished', summary=NEWER, workflow='browser-demo@v2',
                     provider='fixture', model='small', outcome='ok', duration_ms=200,
                     observed_at='2026-01-01T00:00:03Z', **common)
        store.append(kind='turn.finished', track='agent', trajectory_id='unbound',
                     session_id='independent-session', summary=UNRELATED,
                     observed_at='2026-01-01T00:00:04Z')
        self.url = stack.enter_context(serving(data_root=root))

    def test_desktop_clickthrough(self):
        self.clickthrough(1280, 900, phone=False)

    def test_phone_clickthrough(self):
        self.clickthrough(390, 844, phone=True)

    def clickthrough(self, width, height, *, phone):
        context = self.browser.new_context(viewport={'width': width, 'height': height},
                                           is_mobile=phone, has_touch=phone, accept_downloads=True)
        self.addCleanup(context.close)
        page = context.new_page()
        page.set_default_timeout(5000)
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.on('response', lambda response: errors.append(f'{response.status} {response.url}')
                if response.status >= 400 else None)
        self.assertEqual(page.goto(self.url + SCOPE + '/runs').status, 200)

        sidebar = page.locator('aside.items')
        drawer = page.locator('details.drawer-items')
        if phone:
            self.expect(sidebar).to_be_hidden()
            self.expect(drawer).to_be_visible()
            run_link = drawer.locator(f'a[href="{self.run_path}"]')
            self.expect(run_link).to_be_hidden()
            drawer.locator('summary').click()
            self.expect(run_link).to_be_visible()
        else:
            self.expect(drawer).to_be_hidden()
            self.expect(sidebar).to_be_visible()
            run_link = sidebar.locator(f'a[href="{self.run_path}"]')
        run_link.click()
        self.expect(page).to_have_url(self.url + self.run_path)
        self.assert_layout(page, width, phone=phone)
        self.check_narrative(page, width)
        self.check_feedback_and_export(page)
        self.check_insights(page, width, phone=phone)
        self.assertEqual(errors, [])

    def assert_no_horizontal_scroll(self, page, width):
        sizes = page.evaluate('''() => ({viewport: innerWidth,
            document: document.documentElement.scrollWidth,
            main: document.querySelector('main').scrollWidth,
            mainViewport: document.querySelector('main').clientWidth})''')
        self.assertEqual(sizes['viewport'], width, sizes)
        self.assertLessEqual(sizes['document'], width, sizes)
        self.assertLessEqual(sizes['main'], sizes['mainViewport'], sizes)

    def assert_layout(self, page, width, *, phone):
        self.assert_no_horizontal_scroll(page, width)
        rail = page.locator('aside.rail').bounding_box()
        main = page.get_by_role('main').bounding_box()
        if phone:
            self.assertLessEqual(rail['y'] + rail['height'], main['y'] + 1)
            self.assertAlmostEqual(main['x'], 0, delta=1)
            self.assertAlmostEqual(main['width'], width, delta=1)
        else:
            self.assertLessEqual(rail['x'] + rail['width'], main['x'] + 1)
            self.assertAlmostEqual(rail['y'], main['y'], delta=1)

    def check_narrative(self, page, width):
        expect = self.expect
        narrative = page.locator('#narrative-timeline')
        expect(narrative.get_by_role('heading', name='Run narrative timeline')).to_be_visible()
        stage = narrative.locator('details.narrative-stage').filter(has_text='Check output')
        expect(stage.get_by_role('link', name='Check output')).to_be_visible()
        turn = stage.locator('summary').filter(has_text='Turn fixture-turn · Session browser-session')
        expect(turn).to_be_visible()
        expect(stage.get_by_text('fail · R → F', exact=True)).to_be_visible()
        tool = narrative.get_by_text(TOOL_SUMMARY, exact=True)
        turn.click()
        expect(tool).to_be_hidden()
        turn.click()
        expect(tool).to_be_visible()
        events = narrative.get_by_role('combobox', name='Events', exact=True)
        order = narrative.get_by_role('combobox', name='Order', exact=True)
        expect(events).to_have_value('all')
        expect(order).to_have_value('stage')
        events.select_option('tools')
        order.select_option('chronological')
        narrative.get_by_role('button', name='Apply timeline view').click()
        expect(page).to_have_url(re.compile(r'#narrative-timeline$'))
        expect(events).to_have_value('tools')
        expect(order).to_have_value('chronological')
        expect(narrative.locator('.narrative-stage')).to_have_count(0)
        expect(narrative.locator('.trajectory-summary')).to_have_text(['Started fixture inspection', TOOL_SUMMARY])
        expect(narrative.get_by_text(NEWER, exact=True)).to_have_count(0)
        self.assertNotIn(PAYLOAD_MARKER, page.content())
        self.assertNotIn(SECRET, page.content())

        row = narrative.locator('.trajectory-row').filter(has_text=TOOL_SUMMARY)
        row.get_by_role('link', name='View stored event and redacted payload').click()
        expect(page).to_have_url(re.compile(r'#narrative-raw-' + self.tool_event + '$'))
        location = urlsplit(page.url)
        self.assertEqual(location.path, self.run_path)
        self.assertEqual(parse_qs(location.query), {
            'narrative_filter': ['tools'], 'narrative_order': ['chronological'], 'narrative_raw': [self.tool_event],
        })
        expect(events).to_have_value('tools')
        expect(order).to_have_value('chronological')
        raw = row.locator(f'details#narrative-raw-{self.tool_event}')
        expect(raw.locator('summary')).to_have_text('Stored redacted payload')
        expect(raw.locator('pre')).to_be_visible()
        payload = json.loads(raw.locator('pre').inner_text())['verified_payload']
        self.assertEqual(payload['password'], '[REDACTED]')
        self.assertTrue(payload['result'].startswith(PAYLOAD_MARKER))
        self.assertNotIn(SECRET, page.content())
        self.assert_no_horizontal_scroll(page, width)

    def check_feedback_and_export(self, page):
        feedback = page.locator('#rsi-feedback')
        feedback.get_by_role('combobox', name='Feedback label', exact=True).select_option('ui_quality')
        feedback.get_by_label('Reason (optional)', exact=True).fill(FEEDBACK)
        with page.expect_response(lambda response: response.request.method == 'POST'
                                  and response.url == self.url + self.run_path + '/rsi/feedback') as pending:
            feedback.get_by_role('button', name='Save feedback').click()
        self.assertEqual(pending.value.status, 303)
        self.expect(page).to_have_url(self.url + self.run_path + '#rsi-feedback')
        self.expect(feedback.get_by_text('ui_quality — ' + FEEDBACK, exact=True)).to_be_visible()
        page.reload()
        self.expect(feedback.get_by_text('ui_quality — ' + FEEDBACK, exact=True)).to_be_visible()

        page.get_by_role('link', name='Preview failed cases').click()
        self.expect(page).to_have_url(self.url + self.run_path + '/rsi/benchmark')
        with page.expect_download() as pending:
            page.get_by_role('link', name='Download benchmark JSON').click()
        download = pending.value
        self.assertTrue(download.suggested_filename.endswith('.json'))
        exported = download.path().read_text(encoding='utf-8')
        data = json.loads(exported)
        self.assertEqual(data['selection'], 'failed')
        self.assertEqual(len(data['cases']), 1)
        self.assertEqual(data['cases'][0]['input']['event_kinds']['tool.finished'], 1)
        for private in (self.run_id, SECRET, PAYLOAD_MARKER, FEEDBACK):
            self.assertNotIn(private, exported)

    def check_insights(self, page, width, *, phone):
        expect = self.expect
        nav = page.get_by_role('link', name='轨迹与统计', exact=True)
        nav.click()
        expect(page).to_have_url(self.url + SCOPE + '/trajectory')
        expect(nav).to_have_attribute('aria-current', 'page')
        expect(page.get_by_role('heading', name='Insights', exact=True)).to_be_visible()
        self.assert_layout(page, width, phone=phone)
        recorded = page.locator('#insights-events')
        expect(recorded.get_by_text(UNRELATED, exact=True)).to_be_visible()
        expect(recorded.get_by_text(TOOL_SUMMARY, exact=True)).to_be_visible()
        self.assertNotIn(PAYLOAD_MARKER, page.content())

        search = page.get_by_label('Search recorded metadata', exact=True)
        run = page.get_by_label('Run ID', exact=True)
        group = page.get_by_role('combobox', name='Group by', exact=True)
        version_a = page.get_by_role('combobox', name='Version A', exact=True)
        version_b = page.get_by_role('combobox', name='Version B', exact=True)
        page.get_by_role('combobox', name='Track', exact=True).select_option('agent')
        search.fill('Browser comparison')
        run.fill(self.run_id)
        group.select_option('model')
        version_a.select_option('browser-demo@v1')
        version_b.select_option('browser-demo@v2')
        page.get_by_role('button', name='Apply', exact=True).click()
        expect(recorded.locator('.trajectory-summary')).to_have_text([NEWER, OLDER])
        expect(recorded.get_by_text('Showing events 1–2 of 2, newest first.')).to_be_visible()
        expect(page.get_by_role('heading', name='Model groups', exact=True)).to_be_visible()
        model = page.locator('details').filter(has=page.locator('summary').filter(has_text='fixture / small'))
        model.locator('summary').click()
        expect(model.get_by_text('50.0%', exact=True).first).to_be_visible()
        page.get_by_role('link', name='Jump to version comparison').click()
        comparison = page.locator('#insights-versions')
        expect(comparison.get_by_text('A: 0.0% · B: 100.0% · Δ: +100.0 pp', exact=True)).to_be_visible()
        expect(comparison.get_by_text('A: 100.0 · B: 200.0 · Δ: +100.0', exact=True)).to_be_visible()
        self.assert_layout(page, width, phone=phone)
        page.get_by_role('link', name='Jump to events').click()
        recorded.locator('.trajectory-row').filter(has_text=OLDER).get_by_role('link', name='View raw detail').click()
        expect(page.get_by_role('heading', name='Raw trajectory event')).to_be_visible()
        page.get_by_role('link', name='Back to Insights').click()
        expect(search).to_have_value('Browser comparison')
        expect(run).to_have_value(self.run_id)
        expect(group).to_have_value('model')
        expect(version_a).to_have_value('browser-demo@v1')
        expect(version_b).to_have_value('browser-demo@v2')
        expect(recorded.locator('.trajectory-summary')).to_have_text([NEWER, OLDER])
