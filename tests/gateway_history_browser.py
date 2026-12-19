"""Packaged Gateway regression used by the Release CI layout suite."""

from time import time
from unittest.mock import patch
from urllib.parse import urlsplit

import test_dashboard_api_runtime as runtime
import test_gateway_history as history
from playwright.sync_api import expect, sync_playwright

from evolis.core.run_store import RunStore
from evolis.core.trajectory.trajectory import TrajectoryStore
from evolis.surfaces.dashboard import dashboard_react


def exercise(case, capture):
    fixture = runtime.CombinedDashboardTests()
    case.addCleanup(fixture.doCleanups)
    fixture.setUp()
    root = fixture.root / 'profiles' / 'evolis'
    snapshot = RunStore(root).read(fixture.run_id)
    history.check('Q' not in snapshot['task_states'].values())
    with patch('evolis.gateway.ledger.time', return_value=time() - 7200):
        ledger, key = history.register(root, fixture.run_id, 'default')
    store = TrajectoryStore(root)
    store.append(track='agent', kind='approval.resolved', trajectory_id='fixture', run_id=fixture.run_id,
                 agent_runtime='hermes', outcome='denied', error_kind='human_rejected', payload=history.PRIVATE_MARKER)
    with (patch.object(dashboard_react, 'BUNDLE_ROOT', runtime.fixtures.PACKAGED_BUNDLE),
          patch.object(runtime.updates, 'check_releases', return_value=runtime.RELEASES),
          sync_playwright() as playwright, playwright.chromium.launch() as browser):
        for proxied in (False, True):
            site = fixture.browser_site(root, proxied)
            page = browser.new_page()
            page.set_default_timeout(6000)
            if proxied:
                page.context.add_cookies([{'name': 'operator', 'value': 'fixture', 'url': site + '/'}])
            _inspect(page, site, fixture.run_id, capture)
            page.close()
    history.equal(ledger.project(key).state, 'OUTCOME_UNKNOWN')
    history.equal(RunStore(root).read(fixture.run_id), snapshot)


def _inspect(page, site, run_id, capture):
    requests = []
    page.on('request', lambda req: requests.append((req.method, req.url)))
    api = site + '/api/v1/profiles/default/gateway/operations'
    page.goto(site + '/p/default/runs?desk=gateway')
    panel = page.locator('[aria-label="操作历史"]')
    rows = panel.locator('.gw-operation')
    expect(rows).to_have_count(2)
    history.check(not any(api + '/' in url for _, url in requests))
    panel.get_by_label('历史端点').select_option('gateway')
    expect(rows).to_have_count(1)
    panel.get_by_label('时间窗口').select_option('1')
    expect(panel).to_contain_text('此范围暂无可见操作')
    panel.get_by_label('时间窗口').select_option('24')
    expect(rows).to_have_count(1)
    with page.expect_response(lambda r: r.url.startswith(api + '/')) as response:
        rows.click()
    history.equal(response.value.status, 200)
    history.check('endpoint=gateway' in response.value.url and 'window_hours=24' in response.value.url)
    detail = panel.locator('[aria-label="操作详情"]')
    expect(detail).to_contain_text('结果未知')
    expect(detail.locator('.gw-lanes strong')).to_have_text(['Gateway', 'Hermes'])
    expect(detail.locator('.gw-hop')).to_have_count(3)
    detail.get_by_role('button', name='查看证据 · 提交意图').click()
    expect(detail.locator('.gw-note')).to_contain_text('SUBMIT_INTENT')
    expect(detail.get_by_role('link')).to_have_attribute('href', urlsplit(site).path
                                                        + '/p/default/runs/' + run_id)
    for width, height in ((1440, 900), (1280, 800), (390, 844)):
        page.set_viewport_size({'width': width, 'height': height})
        expect(detail.locator('.gw-note')).to_be_visible()
        history.check(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))
        capture(page, f'gateway-{width}x{height}')
    panel.get_by_label('历史端点').select_option('hermes')
    expect(rows).to_contain_text('human_rejected')
    rows.click()
    expect(detail).to_contain_text('已拒绝')
    expect(panel).not_to_contain_text(history.PRIVATE_MARKER)
    history.equal({method for method, _ in requests}, {'GET'})
