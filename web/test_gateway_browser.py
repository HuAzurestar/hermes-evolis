"""Exercise the Gateway desk against real disposable Dashboard listeners."""
import os
from datetime import datetime, timezone
from pathlib import Path
from time import time
from unittest import TestCase, main
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright
import test_clarify_continuation as wakes
from test_workbench_browser import bundle_root, runtime

from evolis.storage.rollups import refresh, stop_index
from evolis.surfaces.dashboard import dashboard_react
from evolis.surfaces.dashboard.dashboard import Event
from evolis.surfaces.dashboard_api.read_common import safe_identifier
from evolis.surfaces.dashboard_api.read_runs import project_indexed_run


def read_only(site, refused):
    def guard(route):
        req = route.request
        if req.method != 'GET' or not req.url.startswith(site + '/'):
            refused.append((req.method, urlsplit(req.url).path))
            route.abort()
        else:
            route.continue_()
    return guard


class GatewayBrowserTests(TestCase):
    def setUp(self):
        case = self.case = wakes.ClarifyContinuationTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.addCleanup(stop_index, case.root)
        self.site = runtime.CombinedDashboardTests()
        self.addCleanup(self.site.doCleanups)
        self.site.setUp()
        bundle = patch.object(dashboard_react, 'BUNDLE_ROOT', bundle_root())
        bundle.start()
        self.addCleanup(bundle.stop)

    def test_empty_then_accepted_then_consumed(self):
        case = self.case
        refresh(case.root, project_indexed_run, safe_identifier)
        site = self.site.browser_site(case.root, False)
        refused = []
        with sync_playwright() as pw, pw.chromium.launch() as browser:
            page = browser.new_page(color_scheme='light', service_workers='block')
            page.route('**/*', read_only(site, refused))
            desk = page.get_by_role('region', name='Gateway', exact=True)
            rows = desk.locator('tbody tr')
            pane = desk.get_by_label('Gateway details')
            self.assertEqual(page.goto(site + '/p/default/runs?desk=gateway').status, 200)
            expect(desk.get_by_role('heading', name='Gateway')).to_be_visible()
            expect(desk.get_by_text('正在读取投影…')).to_have_count(0)
            self.assertIn('暂无可见回执', desk.inner_text())
            self.assertIn('Hook 缓冲（服务级） · 0', desk.inner_text())
            self.assertEqual(rows.count(), 0)
            case.publish()
            before = case.read()
            offer = before['decisions'][-1]
            refresh(case.root, project_indexed_run, safe_identifier)
            for receipt, state, label in [('delivery_accepted', 'Scheduled', '尚无消费回执'),
                                          ('delivery_consumed', 'Done', '原 Run 已确认消费')]:
                # Only the disposable fixture writer changes state; browser requests remain GET-only.
                if receipt == 'delivery_consumed':
                    rows.get_by_role('button').click()
                    page.context.set_offline(True)
                    expect(desk).to_contain_text('连接中断')
                    expect(pane).to_contain_text('签收未确认')
                self.assertTrue(wakes.record_delivery(case.store, before, offer, receipt, 'fixture-turn'))
                if receipt == 'delivery_consumed':
                    expect(pane).not_to_contain_text('原 Run 已确认消费')
                    with page.expect_response(lambda r: 'view=workbench' in r.url and r.status == 200):
                        page.context.set_offline(False)
                    expect(pane).to_contain_text(label)
                    expect(pane.locator('[data-kind=consumed]')).to_have_count(1)
                    expect(pane.locator('[data-kind=ack]')).to_have_count(0)
                    expect(rows.first).to_have_attribute('data-selected', 'true')
                else:
                    self.assertEqual(page.reload().status, 200)
                expect(desk.get_by_role('heading', name='Gateway')).to_be_visible()
                expect(desk.get_by_text('正在读取投影…')).to_have_count(0)
                self.assertEqual(rows.count(), 1)
                self.assertIn(label, pane.inner_text())
                self.assertIn(state, rows.inner_text())
                self.assertEqual(case.read()['revision'], before['revision'])
            # Keep a non-first selection as a second source appears. Replaying
            # the same snapshots must not append duplicate events or arrows.
            self.site.server.events.append(Event('other', 'private-body', datetime.now(timezone.utc), 24))
            desk.get_by_role('button', name='刷新投影').click()
            hook = rows.filter(has_text='Hook')
            hook.get_by_role('button').click()
            expect(pane).to_contain_text('24 B')
            for _ in range(2):
                page.context.set_offline(True)
                expect(desk).to_contain_text('连接中断')
                with page.expect_response(lambda r: 'view=workbench' in r.url and r.status == 200):
                    page.context.set_offline(False)
                expect(desk.get_by_role('button', name='刷新投影')).to_be_enabled()
                expect(rows).to_have_count(2)
                expect(hook).to_have_attribute('data-selected', 'true')
                expect(pane.locator('[data-kind=ack]')).to_have_count(1)
                expect(pane.locator('[data-kind=consumed]')).to_have_count(0)
            print('empty → accepted → consumed, GET only', site, flush=True)
        self.assertEqual(refused, [])

    def test_pr_without_ci_receipts_is_not_a_gateway_event(self):
        case = self.case
        before = case.read()
        control = before['control']
        control['development_issue'] = {'repository': 'example/project'}
        case.store.commit(case.run_id, expected_revision=before['revision'], task_states={}, control=control,
                          decision=dict(kind='task_tool_finished', tool_name='evolis_review_promote', status='ok',
                                        result=dict(pr_number=17, pr_url='https://github.com/example/project/pull/17')))
        refresh(case.root, project_indexed_run, safe_identifier)
        site = self.site.browser_site(case.root, False)
        refused = []
        with sync_playwright() as pw, pw.chromium.launch() as browser:
            page = browser.new_page(service_workers='block', viewport={'width': 390, 'height': 844})
            page.route('**/*', read_only(site, refused))
            page.goto(site + '/p/default/runs?desk=gateway')
            desk = page.get_by_role('region', name='Gateway', exact=True)
            pick = desk.get_by_label('核对 CI')
            expect(pick).to_be_visible()
            pick.select_option(index=1)
            panel = desk.get_by_role('region', name='CI 证据', exact=True)
            expect(panel).to_contain_text('example/project#17')
            for stage in ('CI 完成', '回执到达', '唤醒原会话', '原 Run 消费'):
                expect(panel.get_by_text(stage, exact=True)).to_have_count(1)
            expect(panel.get_by_role('link', name='原 Run')).to_have_attribute('href', '/p/default/runs/' + case.run_id)
            expect(desk.locator('tbody tr')).to_have_count(0)
            self.capture(page, 'ci-gaps', True)
            # An unrelated service receipt must neither displace the selected PR nor fill any CI gap.
            page.context.set_offline(True)
            expect(desk).to_contain_text('连接中断')
            self.site.server.events.append(Event('other', 'private-body', datetime.now(timezone.utc), 12))
            page.context.set_offline(False)
            expect(desk.locator('tbody tr')).to_have_count(1)
            expect(panel.get_by_text('未知', exact=True)).to_have_count(4)
            expect(panel).to_contain_text('example/project#17')
            expect(panel.locator('.gw-hop')).to_have_count(0)
            pick.select_option(index=0)
            expect(panel).to_have_count(0)
        self.assertEqual(refused, [])

    def test_delegation_is_opt_in_and_revision_scoped(self):
        case = self.case
        before = case.read()
        control = before['control']
        owner = control['claims']['intake']
        control['await'] = dict(operation_id='current', handle={'capability': 'private-capability'})
        decision = dict(kind='external_operation_started', task_name='intake', status='waiting',
                        provider='multica-review', operation_id='current', started_at=time(),
                        retry_count=2, target={'secret': 'private-target'}, **owner)
        snapshot = case.store.commit(case.run_id, expected_revision=before['revision'],
                                     task_states={'intake': 'Q'}, decision=decision, control=control)
        refresh(case.root, project_indexed_run, safe_identifier)
        site = self.site.browser_site(case.root, False)
        refused, reads = [], []
        with sync_playwright() as pw, pw.chromium.launch() as browser:
            page = browser.new_page(service_workers='block', viewport={'width': 1440, 'height': 900})
            page.route('**/*', read_only(site, refused))
            page.on('response', lambda res: reads.append((res.url, res.status)))
            self.assertEqual(page.goto(site + '/p/default/runs?desk=gateway').status, 200)
            desk = page.get_by_role('region', name='Gateway', exact=True)
            expect(desk.get_by_role('heading', name='Gateway')).to_be_visible()
            expect(desk.get_by_text('正在读取投影…')).to_have_count(0)
            self.assertEqual(desk.locator('tbody tr').count(), 0)
            self.assertFalse(any(case.run_id in url for url, _ in reads))
            revision = snapshot['revision']
            pick = desk.get_by_label('核对委派')
            self.assertEqual(pick.count(), 1, desk.inner_text())
            pick.select_option(value=f'{case.run_id}:{revision}')
            expect(desk.get_by_text('核对中…')).to_have_count(0)
            self.assertIn((f'{site}/api/v1/profiles/default/runs/{case.run_id}?revision={revision}', 200), reads)
            self.assertIn('等待外部审核', desk.inner_text())
            self.assertIn('Evolis → Multica review', desk.locator('tbody td').first.inner_text())
            self.assertIn('执行结果未知', desk.inner_text())
            self.assertNotIn('private-', desk.inner_text())
            self.assertNotIn('Failed', desk.locator('tbody').inner_text())
            self.capture(page, 'delegation', True)
            pick.select_option(value='')
            expect(desk.locator('tbody tr')).to_have_count(0)
            self.assertNotIn('Multica review', desk.inner_text())
            self.assertEqual(case.read()['revision'], revision)
            print('Q delegation: revision pinned, cleared, GET only', site, revision, flush=True)
        self.assertEqual(refused, [])

    def test_direct(self):
        self.exercise(False)

    def test_prefix(self):
        self.exercise(True)

    def exercise(self, proxy):
        case = self.case
        case.publish()
        before = case.read()
        offer = before['decisions'][-1]
        now = time()
        case.store.commit(case.run_id, expected_revision=before['revision'], task_states={}, decision={
            'kind': wakes.ATTEMPT, 'attempt_id': uuid4().hex, 'delivery_id': offer['delivery_id'],
            'task_name': 'intake', 'status': 'refused', 'reason': 'gateway_connect_failed', 'at': now,
            'channel': 'cli_resume', 'backoff_seconds': 120, 'next_retry_at': now + 120,
        })
        revision = case.read()['revision']
        refresh(case.root, project_indexed_run, safe_identifier)
        site = self.site.browser_site(case.root, proxy)
        self.site.server.events.append(Event('private-query', 'private-body', datetime.now(timezone.utc), 12))
        scope = site + '/p/default/runs'
        api = site + '/api/v1/profiles/default'
        seen, refused, errors = [], [], []
        with sync_playwright() as pw, pw.chromium.launch() as browser:
            context = browser.new_context(viewport={'width': 1440, 'height': 900}, color_scheme='dark',
                                          service_workers='block')
            if proxy:
                context.add_cookies([{'name': 'operator', 'value': 'fixture', 'url': site}])

            context.route('**/*', read_only(site, refused))
            page = context.new_page()
            page.on('pageerror', lambda err: errors.append(str(err)))
            page.on('response', lambda res: seen.append((res.url, res.status)))
            page.set_default_timeout(8000)
            response = page.goto(scope + '?desk=gateway')
            self.assertEqual(response.status, 200)
            desk = page.get_by_role('region', name='Gateway', exact=True)
            pane = desk.get_by_label('Gateway details')
            rows = desk.locator('tbody tr')
            expect(desk.get_by_role('heading', name='Gateway')).to_be_visible()
            expect(desk.get_by_text('正在读取投影…')).to_have_count(0)
            print('gateway', site, response.status, [(urlsplit(u).path, s) for u, s in seen if u.startswith(api)],
                  flush=True)
            self.assertEqual(rows.count(), 2)
            self.assertIn((api + '/system', 200), seen)
            self.assertTrue(any(u.startswith(api + '/runs?') and 'view=workbench' in u and status == 200
                                for u, status in seen))
            self.assertFalse(any(u.startswith(api + '/runs/') for u, _ in seen))
            wake = rows.filter(has_text='Wake').get_by_role('button')
            wake.click()
            expect(pane).to_contain_text('gateway_connect_failed')
            expect(pane).to_contain_text('120 s')
            expect(pane).to_contain_text('非回执时间')
            self.assertNotIn('private-', desk.inner_text())
            self.assertNotIn(offer['delivery_id'], desk.inner_text())
            first = rows.filter(has_text='Wake').locator('td').first.inner_text()
            self.assertIn('唤醒原会话', first)
            self.assertIn('Evolis → 目标宿主未知', first)
            self.assertIn('退避中，未确认消费', first)
            self.assertIn('缺失证据', pane.inner_text())
            evidence = pane.get_by_role('button', name='查看证据')
            self.assertEqual(evidence.get_attribute('aria-expanded'), 'false')
            evidence.click()
            expect(pane).to_contain_text('不代表请求已送达')
            self.assertFalse(any(u.startswith(api + '/runs/') for u, _ in seen))
            self.capture(page, 'events', proxy)
            evidence.click()
            pane.get_by_role('button', name='Owner 操作记录').click()
            expect(pane.get_by_text('正在读取…')).to_have_count(0)
            self.assertIn('intake · claim', pane.inner_text())
            self.assertIn('不计作投递回执', pane.inner_text())
            self.capture(page, 'owner', proxy)
            self.assertIn((api + '/runs/' + case.run_id + '/milestones', 200), seen)
            wake.press('ArrowDown')
            expect(pane).to_contain_text('12 B')
            with page.expect_response(lambda r: r.url == api + '/system' and r.status == 200):
                desk.get_by_role('button', name='刷新投影').click()
            expect(desk.get_by_role('button', name='刷新投影')).to_be_enabled()
            expect(pane).to_contain_text('12 B')
            expect(pane.get_by_role('button', name='查看证据')).to_have_attribute('aria-expanded', 'false')
            expect(pane.locator('time')).to_have_count(1)
            self.assertEqual(pane.get_by_role('link').count(), 0)
            desk.get_by_role('button', name='Waiting 1').click()
            expect(rows).to_have_count(1)
            search = desk.get_by_role('searchbox')
            search.fill('no-match')
            expect(rows).to_have_count(0)
            expect(pane).not_to_contain_text(case.run_id)
            search.fill(case.run_id)
            expect(rows).to_have_count(1)
            desk.get_by_role('button', name='清除筛选').click()
            desk.get_by_label('Filter endpoint').select_option(label='Dashboard Hook')
            expect(rows).to_have_count(1)
            expect(pane).to_contain_text('服务已接收')
            expect(desk.get_by_role('button', name='Endpoints', exact=True)).to_have_count(0)
            pane.locator('[data-kind=ack]').click()
            expect(pane).to_contain_text('仅服务级签收')
            line = pane.locator('.gw-vector').bounding_box()
            lanes = pane.locator('.gw-lanes strong')
            start, end = lanes.first.bounding_box(), lanes.last.bounding_box()
            self.assertAlmostEqual(line['x'], start['x'] + start['width'] / 2, delta=2)
            self.assertAlmostEqual(line['x'] + line['width'], end['x'] + end['width'] / 2, delta=2)
            self.capture(page, 'hook-ack', proxy)
            desk.get_by_role('button', name='清除筛选').click()
            expect(rows).to_have_count(2)
            self.assertNotIn('daemon', ' '.join(rows.all_inner_texts()).lower())
            coverage = desk.get_by_role('button', name='证据范围与契约缺口')
            self.assertEqual(coverage.get_attribute('aria-expanded'), 'false')
            coverage.click()
            self.assertIn('进程不是端点', desk.inner_text())
            self.assertIn('不按时间或工单拼接', desk.inner_text())
            coverage.click()
            desk.get_by_label('筛选用途').select_option(label='唤醒原会话')
            expect(rows).to_have_count(1)
            desk.get_by_label('筛选参与方').select_option(label='Dashboard 接收器')
            expect(rows).to_have_count(0)
            expect(pane).not_to_contain_text(case.run_id)
            desk.get_by_label('筛选参与方').select_option(label='Evolis')
            expect(rows).to_have_count(1)
            pane.get_by_role('button', name='端点详情 · 会话唤醒').click()
            expect(pane).to_contain_text('未提供实例')
            self.assertNotIn('Healthy', desk.inner_text())
            self.assertIn('服务对象', pane.inner_text())
            self.assertIn('非调用链', pane.inner_text())
            self.assertIn('原 Run 会话', pane.inner_text())
            search.clear()
            page.set_viewport_size({'width': 1280, 'height': 800})
            self.capture(page, 'endpoints', proxy)
            pane.locator('.gw-related').first.click()
            expect(pane).to_contain_text('gateway_connect_failed')
            page.set_viewport_size({'width': 390, 'height': 844})
            self.capture(page, 'narrow', proxy)
            for selector in ('.gw-canvas', '.gw-scroll'):
                area = desk.locator(selector).first
                self.assertTrue(area.evaluate('(el) => el.scrollWidth <= el.clientWidth + 1'), selector)
            actor = pane.locator('.gw-lanes strong').first.bounding_box()
            label = pane.locator('.gw-hop b').first.bounding_box()
            marker = pane.locator('.gw-vector').first.bounding_box()
            when = pane.locator('.gw-hop small').first.bounding_box()
            self.assertLess(label['y'] + label['height'], marker['y'])
            self.assertLess(marker['y'] + marker['height'], when['y'])
            self.assertAlmostEqual(actor['x'] + actor['width'] / 2, marker['x'], delta=2)
            self.assertAlmostEqual(actor['x'] + actor['width'] / 2, label['x'] + label['width'] / 2, delta=2)
            page.set_viewport_size({'width': 1440, 'height': 900})
            page.evaluate('window.gatewaySentinel = 1')
            owner = pane.get_by_role('link', name='Open Run')
            self.assertEqual(owner.get_attribute('href'), urlsplit(scope).path + '/' + case.run_id)
            owner.click()
            self.assertEqual(page.url, scope + '/' + case.run_id)
            expect(page.locator('main')).to_contain_text(case.run_id[:8])
            page.get_by_role('link', name='Gateway', exact=True).click()
            expect(rows).to_have_count(2)
            self.assertEqual(page.evaluate('window.gatewaySentinel'), 1)
            self.assertEqual(page.reload().status, 200)
            expect(rows).to_have_count(2)
            context.close()
        self.assertEqual(errors, [])
        self.assertEqual(refused, [])
        self.assertEqual(case.read()['revision'], revision)
        print('verified owner, filters, stages, backoff, hook, endpoints, reload, GET only', site, revision)

    def capture(self, page, name, proxy):
        self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))
        if proxy and (directory := os.environ.get('GATEWAY_OUTPUT')):
            page.screenshot(path=Path(directory) / f'{name}.png', animations='disabled', full_page=True)


if __name__ == '__main__':
    main()
