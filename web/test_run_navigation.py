"""Exercise the current React build against a disposable loopback Profile."""
from http import HTTPStatus
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright
from test_workbench_browser import bundle_root, runtime

from evolis.core.checkout import Checkout
from evolis.core.interaction import begin_interaction
from evolis.core.session_binding import Caller, SessionBinding
from evolis.core.workflow import CapabilityRegistry
from evolis.surfaces.dashboard import dashboard_react

__all__ = ['NavigationTests']


def _seed_workset(profile):
    (profile / 'config.yaml').write_text('dashboard:\n  public_url: https://hermes.example/agent\n')
    binding = SessionBinding(profile)
    targets = []
    for index in range(9):  # plus the unlinked Run from fixture.setUp
        session = f'local-{index:064x}'
        caller = Caller(session, f'agent:evolis:local:dm:{index}')
        run_id = binding.run(caller, {'workflow_name': 'demo', 'summary': f'Workspace check {index + 1}'},
                             CapabilityRegistry({}, {}))['run_id']
        targets.append((run_id, f'https://hermes.example/agent/chat?profile=evolis&resume={session}'))
        checkout = Checkout(binding, {})
        claim = checkout.submit(caller, 'A', 'claim')
        if not claim['accepted']:
            raise AssertionError(f'Could not claim fixture {index}')
        if index == 0:
            snap = binding.store.read(run_id)
            begin_interaction(binding.store, run_id, expected_revision=snap['revision'], task_name='A',
                              claim_id=snap['control']['claims']['A']['claim_id'], turn_id='fixture',
                              call_id='fixture', reason='Select the release scope', mode='question',
                              questions=[dict(question='Scope?', kind='text_input')])
        if index == 1:
            completed = checkout.submit(caller, 'A', 'success')
            if not completed['accepted']:
                raise AssertionError('Could not complete the isolated fixture')
    return binding, targets


def _check_filters(page, table):
    filters = page.get_by_role('navigation', name='Quick Run filters')
    for label, count in [('Active', 8), ('Completed', 1), ('Inactive', 1), ('All', 10)]:
        link = filters.get_by_role('link', name=label, exact=True)
        link.click()
        expect(link).to_have_attribute('aria-current', 'page')
        expect(table.locator('tbody tr')).to_have_count(count)
        query = parse_qs(urlsplit(page.url).query)
        expected = {'workflow_id': ['demo'], 'sort': ['updated_desc']}
        if label != 'All':
            expected['status'] = [label.lower()]
        if query != expected:
            raise AssertionError(f'{label} produced {query}, expected {expected}')
        if label != 'All':
            expect(table.get_by_text(label, exact=True)).to_have_count(count)
        if label == 'Active':
            expect(table.get_by_text('Execution lease verified')).to_have_count(0)


def _switch_runs(page, table, targets, unbound):
    pending, destination = targets[0]
    completed, other = targets[1]
    row = table.locator('tr').filter(has=page.locator(f'a[href*="/runs/{unbound}"]'))
    expect(row.get_by_text('No verified Session link', exact=False)).to_be_visible()
    expect(row.locator('a[target="_blank"]')).to_have_count(0)
    request = table.locator('tr').filter(has=page.locator(f'a[href*="/runs/{pending}"]'))
    order = table.locator('tbody a[href*="/runs/"]').evaluate_all('links => links.map(a => a.href)')
    expect(request.get_by_text('Input required', exact=True)).to_be_visible()
    expect(request.get_by_role('link', name='Open Session')).to_have_attribute('href', destination)
    request.locator(f'a[href*="/runs/{pending}"]').click()
    pane = page.get_by_role('complementary', name='Selected Run')
    expect(pane).to_have_attribute('data-run', pending)
    expect(pane).to_have_attribute('data-ready', 'true')
    pane.get_by_role('link', name='Full trace', exact=False).click()
    rail = page.get_by_role('navigation', name='Switch Run')
    expect(rail.get_by_role('listitem')).to_have_count(10)
    if rail.locator('li a[href*="/runs/"]').evaluate_all('links => links.map(a => a.href)') != order:
        raise AssertionError('Run links or ordering changed across the workset switch')
    selected = rail.locator('li').filter(has=page.locator('a[aria-current="page"]'))
    detail = page.get_by_role('complementary', name='Run details')
    for view in (selected, detail):
        expect(view.get_by_text('Inactive', exact=True)).to_be_visible()
        expect(view.get_by_text('Input required', exact=True)).to_be_visible()
    expect(selected.get_by_role('link', name='View Session history')).to_have_attribute('href', destination)
    expect(page.get_by_text('Select the release scope', exact=True)).to_be_visible()
    reads = []
    page.on('request', lambda req: reads.append(req.url)
            if urlsplit(req.url).path.endswith(f'/runs/{pending}') else None)
    page.get_by_role('button', name='Hermes Dashboard · Session history').click()
    current = page.locator('header').get_by_role('link', name='View Session history')
    expect(current).to_have_attribute('href', destination)
    with page.expect_popup() as opened:
        current.click()
    expect(opened.value).to_have_url(destination)
    expect(opened.value.locator('body')).to_have_text('History fixture')
    opened.value.close()
    if reads:
        raise AssertionError('Opening the header fetched the Run again')
    rail.locator(f'a[href*="/runs/{completed}"]').click()
    expect(current).to_have_attribute('href', other)
    expect(detail.get_by_text('Completed', exact=True)).to_be_visible()
    rail.locator(f'a[href*="/runs/{unbound}"]').click()
    expect(detail.get_by_text('Active', exact=True)).to_be_visible()
    expect(current).to_have_count(0)
    expect(page.locator('header').get_by_text('No verified Session link', exact=False)).to_be_visible()
    expect(page.get_by_role('link', name='Open Session', exact=True)).to_have_count(0)


class NavigationTests(TestCase):
    def test_activity_filters_and_bound_session_history(self):
        fixture = runtime.CombinedDashboardTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        binding, targets = _seed_workset(fixture.root / 'profiles' / 'evolis')
        site = fixture.server.url
        pending = targets[0][0]
        saved = binding.store.read(pending)['revision']
        with patch.object(dashboard_react, 'BUNDLE_ROOT', bundle_root()), sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                page = browser.new_page(viewport={'width': 1440, 'height': 900})
                page.set_default_timeout(6500)
                page.context.route('https://hermes.example/**', lambda route: route.fulfill(body='History fixture'))
                posts = []
                page.context.on('request', lambda req: posts.append(req.url) if req.method == 'POST' else None)
                result = page.goto(site + '/p/evolis/runs?workflow_id=demo&sort=updated_desc')
                if not result or result.status != HTTPStatus.OK:
                    self.fail(f'Runs page unavailable at {site}')
                table = page.get_by_role('table', name='Runs')
                expect(table.locator('tbody tr')).to_have_count(10, timeout=12000)
                toggle = page.get_by_role('button', name='Hermes Dashboard · Session history')
                toggle.click()
                expect(page.get_by_text('No verified Dashboard home', exact=False)).to_be_visible()
                expect(page.locator('header a[href*="resume="]')).to_have_count(0)
                toggle.click()
                page.evaluate('window.__navigationSentinel = "same-document"')
                _check_filters(page, table)
                _switch_runs(page, table, targets, fixture.run_id)
                if page.evaluate('window.__navigationSentinel') != 'same-document':
                    self.fail('Quick filters or Run switch replaced the document')
                page.goto(f'{site}/p/evolis/runs/{pending}?revision={saved}')
                expect(page.get_by_text(f'Viewing committed revision {saved}.')).to_be_visible()
                toggle.click()
                expect(page.locator('a[href*="resume="]')).to_have_count(0)
                expect(page.get_by_role('button', name='Copy resume command')).to_have_count(0)
                if posts or binding.store.read(pending)['revision'] != saved:
                    self.fail('Viewing Session history caused a POST or changed the pending Run')
            finally:
                browser.close()
