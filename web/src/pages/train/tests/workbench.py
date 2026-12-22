"""Exercise a new Train UI build with the #229 Dashboard, disposable storage, no external writes.

With an installed wheel and Playwright, set HOME, HERMES_HOME and TMPDIR below
an empty lab and run its python -IB workbench.py BUILD FRESH_OUTPUT from there.
"""
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from evolis.contracts.dashboard_train import TrainConfig
from evolis.surfaces.dashboard import dashboard_react
from evolis.surfaces.dashboard.dashboard import DashboardServer
from evolis.surfaces.dashboard_api.transport import run_dashboard
from evolis.surfaces.train_control import TrainControl
from evolis.workflows.merge_train.planning import Car
from evolis.workflows.merge_train.queue import ExternalLanding, RunNode


def seed(root):
    control = TrainControl(root, 'develop')
    b, a, c, d = [x.ljust(32, '0') for x in 'bacd']
    for i, key in enumerate((b, a, c)):
        suffix = '20261214000000-' + key[:3]
        car = Car('release-' + suffix, key.ljust(40, '0'), fixed_tag='0.3.47.' + suffix.replace('-', '.'))
        control.fleet.add(i, RunNode(key, car, status='completed', no_pack=key == b))
    control.fleet.add(3, RunNode(d, None, after=(b, c), placeholder=True))
    assert control.read('plan')['batches'] == [[b], [a, c]]
    return control


def check(page, base, out, control, trace):
    reads, errors = trace['reads'], trace['errors']

    def guard(route):
        req = route.request
        if req.method == 'GET' and req.url.startswith(base + '/'):
            route.continue_()
        else:
            errors.append((req.method, urlsplit(req.url).path))
            route.abort()

    def record(response):
        u = urlsplit(response.url)
        if '/train/' in u.path:
            reads.append([u.path, u.query, response.status])

    def button(name):
        return page.get_by_role('button', name=name, exact=True)

    def snap(name):
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        assert not page.locator('details').count() and not errors, errors
        page.screenshot(path=out / (name + '.png'), full_page=True, animations='disabled', scale='css')

    page.route('**/*', guard)
    page.on('pageerror', lambda exc: errors.append(str(exc)))
    page.on('response', record)
    assert page.goto(base + '/p/default/train').status == 200
    expect(page.locator('.tw-group')).to_have_count(2)
    assert all(r[1:] == ['target=develop', 200] for r in reads)
    assert {r[0] for r in reads} == {f'/api/v1/profiles/default/train/{k}' for k in ('plan','queue','graph','config')}
    assert page.locator('.tw-heads > div').count() == 4
    assert page.locator('.tw-tile[data-lane="2"]').count() == 1
    assert page.locator('.tw-map path[marker-end]').count() == 2
    page.locator('.tw-tile[data-lane="0"]').last.click()
    assert 'd0000000' in page.locator('.tw-inspector').inner_text()
    assert '未接入' in page.locator('.tw-sequence').inner_text()
    assert page.locator('fieldset:disabled').count() == 1
    snap('live-fixture-lanes')
    button('硬依赖').click()
    assert page.locator('path[data-edge="member"]').count() == 0
    button('批次成员').click()
    assert page.locator('path[data-edge="dependency"]').count() == 0
    button('依赖 DAG').click()
    assert page.locator('.train-node').count() == 4
    snap('live-fixture-dag')
    button('发车组装台').click()
    assert page.locator('.train-batch').count() == 2 and not page.locator('.train-node').count()
    for batch, expected in zip(page.locator('.train-batch').all(),control.read('plan')['batches'],strict=True):
        assert all(item[:8] in batch.inner_text() for item in expected)
    snap('live-fixture-assembly')
    start = len(reads)
    button('模拟演示').click()
    assert '非真实验收' in page.locator('.train-desk h1').inner_text()
    assert page.locator('.train-desk a, .train-desk fieldset').count() == 0
    assert page.locator('.tw-tile[data-lane="2"]').count() == 1
    scenario = page.get_by_label('模拟场景')
    project = page.get_by_role('combobox',name='项目', exact=True)
    train = page.get_by_role('combobox',name='列车', exact=True)
    scenario.select_option(index=1)
    assert 'M 占用' in page.locator('.tw-summary').inner_text()
    snap('mock-in-flight')
    train.select_option(index=1)
    assert scenario.input_value() == '0'
    project.select_option(index=1)
    assert 'TRN-007' not in train.inner_text() and 'TRN-012' in train.inner_text()
    train.select_option(index=1)
    assert 'TRN-016' in page.locator('.tw-badge').inner_text()
    project.select_option(index=0)
    assert scenario.input_value() == '1'
    for i in (2,3,4):
        scenario.select_option(index=i)
        assert ('验证中' in page.locator('.tw-tile[data-lane="1"]').last.inner_text()) == (i != 4)
        assert page.locator('.tw-tile[data-lane="2"]').count() == int(i != 3)
    scenario.select_option(index=2)
    page.emulate_media(color_scheme='light')
    page.set_viewport_size({'width':1280,'height':800})
    snap('mock-combined')
    page.set_viewport_size({'width':390,'height':844})
    snap('mock-mobile')
    trace['simulation_train_requests'] = len(reads)-start
    assert trace['simulation_train_requests'] == 0
    button('返回真实数据').click()
    expect(page.locator('.tw-group')).to_have_count(2)
    assert not page.locator('.tw-simulation').count()
    snap('live-fixture-mobile')
    assert control.read('config')['revision'] == 4

    # Source pins and planned partners are not evidence of a pack or a promotion.
    b, a, c, d = [key.ljust(32, '0') for key in 'bacd']
    page.locator('.tw-tile[data-lane="0"]').last.click()
    button('执行核对').click()
    panel = page.get_by_role('region', name='执行核对')
    picker = panel.get_by_role('combobox', name='核对节点')
    expect(picker).to_have_value(d)
    expect(panel).to_contain_text('尚未绑定')
    assert not panel.locator('a').count()
    snap('unbound-mobile')
    page.set_viewport_size({'width': 1440, 'height': 900})
    picker.select_option(c)
    expect(panel.locator('a')).to_have_attribute('href', '/p/default/runs/' + c)
    expect(panel.locator('code')).to_have_text(c.ljust(40, '0'))
    receipts = panel.locator('.tw-receipts')
    expect(receipts.get_by_text('无法核实', exact=True)).to_have_count(2)
    expect(receipts).to_contain_text('队列未标记落地')
    assert '0.3.47.' not in receipts.inner_text() and a not in receipts.inner_text()
    button('发车组装台').click()
    expect(page.locator('.train-batch').last).to_contain_text('预演批次')
    button('核对所选节点的执行结果').click()
    expect(picker).to_have_value(c)
    snap('preview-not-a-receipt')

    old_config = TrainConfig.model_validate(control.read('config')).model_dump(mode='json')
    # Only the disposable fixture writer sees these synthetic reconciliation receipts.
    # Land B then C, never A: D waits on B+C, not C's former preview partner A.
    for revision, run_id in enumerate((b, c), start=4):
        control.fleet.reconcile_landed(run_id, ExternalLanding(
            base_sha='1' * 40, landing_sha=str(revision) * 40, method='fixture',
            plan_id=run_id, reviewed_revision=revision, promotion_run_id='f' * 32))
        button('刷新').click()
        expect(panel).to_contain_text(f'队列快照 · develop · r{revision + 1}')
        picker.select_option(d)
        expect(page.get_by_text('服务端允许启动 · 尚未创建 Run')).to_have_count(int(run_id == c))
        assert control.read('graph')['dag']['startable'] == ([d] if run_id == c else [])
        picker.select_option(run_id)
        expect(receipts).to_contain_text('队列状态 · 已落地')
        expect(receipts.get_by_text('无法核实', exact=True)).to_have_count(2)
        assert 'f' * 32 not in panel.inner_text() and str(revision) * 40 not in panel.inner_text()
        assert panel.locator('a').count() == 1
    page.emulate_media(color_scheme='dark')
    snap('landed-no-promotion-binding')
    picker.select_option(a)
    expect(receipts).to_contain_text('队列未标记落地')
    assert control.read('config')['revision'] == 6
    trace['synthetic_landings'] = [b, c]
    trace['startable_after_both'] = [d]

    # Serve an older, valid config from this same lab alongside the new graph.
    # A refresh with a split revision must withdraw the displayed result.
    def stale_config(route):
        assert route.request.method == 'GET'
        route.fulfill(json=old_config)

    picker.select_option(c)
    expect(receipts).to_contain_text('队列状态 · 已落地')
    page.route('**/train/config?target=develop', stale_config)
    button('刷新').click()
    expect(page.get_by_text('接口数据缺失或版本不一致', exact=False)).to_be_visible()
    expect(panel).to_have_count(0)
    expect(page.get_by_text('等待同一版本的列车数据，暂不展示执行结果。')).to_be_visible()
    trace['stale_config_fixture'] = old_config['revision']
    page.unroute('**/train/config?target=develop', stale_config)
    button('刷新').click()
    expect(receipts).to_contain_text('队列状态 · 已落地')
    assert control.read('config')['revision'] == 6
    page.route('**/train/dag', lambda route: route.fulfill(status=404, json={}), times=1)
    button('Workflow DAG').click()
    expect(page.get_by_text('看板不可用（HTTP 404）', exact=False)).to_be_visible()
    assert not page.locator('.tw-board fieldset, .tw-flow').count()
    button('返回列车').click()
    expect(receipts).to_contain_text('队列状态 · 已落地')
    assert control.read('config')['revision'] == 6 and not errors


def main():
    assert __debug__ and sys.flags.isolated
    assert all(Path(os.environ[k]).resolve().is_relative_to(Path.cwd()) for k in ('HOME','HERMES_HOME','TMPDIR'))
    bundle, out = map(lambda p: Path(p).resolve(),sys.argv[1:])
    assert (bundle/'index.html').is_file() and out.is_relative_to(Path.cwd())
    dashboard_react.BUNDLE_ROOT = bundle
    out.mkdir()
    with TemporaryDirectory(dir=os.environ['TMPDIR']) as directory,sync_playwright() as pw:
        data = Path(directory)
        control = seed(data)
        server = DashboardServer(0,data_root=data,initial_profile='default')
        worker = Thread(target=run_dashboard,args=(server,),daemon=True)
        trace = {'port':server.server_port,'errors':[],'reads':[],'scope':'Loopback, real GETs, synthetic Fleet and landings; no production evidence'}
        worker.start()
        try:
            browser = pw.chromium.launch(args=['--disable-background-networking'])
            try:
                page = browser.new_page(viewport={'width':1600,'height':1000},color_scheme='dark',service_workers='block')
                check(page,server.url,out,control,trace)
            finally:
                browser.close()
        finally:
            server.update_check.shutdown()
            worker.join(10)
            server.server_close()
            trace['stopped'] = not worker.is_alive()
            (out/'trace.json').write_text(json.dumps(trace,indent=2)+'\n')
            assert trace['stopped'] and not trace['errors'],trace
    print(trace)


if __name__=='__main__':
    main()
