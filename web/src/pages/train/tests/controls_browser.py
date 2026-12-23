"""Packaged UI via the disposable operator proxy. Only fixture Git refs; no external calls."""
import os
import sys
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright
from test_train_preview import PreviewTests
from test_train_single_preparation import SinglePreparationTests

from evolis.surfaces.dashboard import dashboard_react


def submit(page, action, result):
    button = lambda name: page.get_by_role('button', name=name, exact=True)
    button(action).click()
    with page.expect_response(lambda r: r.request.method == 'POST') as write:
        button('确认提交').click()
    assert write.value.status == 200, write.value.text()
    expect(page.get_by_role('status').filter(has_text=result)).to_be_visible()
    return write.value.json()


def single(case, page):
    pack = submit(page, '单车预合包 · ' + case.anchor, '待核验')
    assert pack['accepted'] == [case.anchor] and not case.index.current('develop')
    page.get_by_label('已核验的包 ID').fill(pack['pack_id'])
    receipt = submit(page, '发车预留', '已核对发车预留')
    assert receipt['pack_id'] == case.index.current('develop')['pack_id'] == pack['pack_id']
    assert receipt['status'] == 'pending_promotion'
    submit(page, '释放未绑定预留', '已释放发车位')
    assert case.index.current('develop') is None


def workflow(case, page):
    def click(name):
        page.get_by_role('button', name=name, exact=True).click()
    click('新增热测')
    issue = str(uuid4())
    page.get_by_label('项目 UUID').fill(case.project)
    page.get_by_label('工单 UUID').fill(issue)
    click('声明节点')
    click('取消')
    assert not case.fetch('dag')['nodes']
    click('新增热测')
    page.get_by_label('项目 UUID').fill(case.project)
    page.get_by_label('工单 UUID').fill(issue)
    heat = submit(page, '声明节点', '已核对画布')['resource_ref']
    click('新增晋级')
    promo = submit(page, '声明节点', '已核对画布')['resource_ref']
    page.get_by_label('聚焦节点').select_option(promo)
    page.get_by_label('优先级 −100 至 100').fill('25')
    submit(page, '更新优先级与策略', '已核对画布')
    assert case.fetch('dag')['nodes'][1]['priority'] == 25
    page.get_by_label('聚焦节点').select_option(heat)
    source = case.fixture(issue, 1)
    click('刷新看板')
    page.get_by_label('已入队的热测 Run ID').fill(source)
    submit(page, '绑定来源', '已核对画布')
    case.pair(2)
    click('刷新看板')
    expect(page.locator('.tw-flow')).to_have_count(4)
    page.get_by_label('关系', exact=True).select_option('批次成员')
    expect(page.locator('.tw-board path[stroke-dasharray]')).to_have_count(1)
    page.get_by_label('关系', exact=True).select_option('全部')
    click('聚焦工单')
    click('聚焦工单')
    op = submit(page, '记录预演 #1', '原生交接')
    assert case.fetch('operations/' + op['operation_id']) == op
    assert case.fetch('assembly')['dispatch_slot'] is None
    assert 'ordered_source_run_ids' in page.locator('.tw-board').inner_text()
    assert not page.get_by_role('button', name='单车预合包').count()
    click('新增热测')
    page.get_by_label('工单 UUID').fill(str(uuid4()))
    click('声明节点')
    case.fleet.set_pause(case.fleet.read().revision, paused=True, reason='changed')
    with page.expect_response(lambda r: r.request.method == 'POST') as conflict:
        click('确认提交')
    assert conflict.value.status == 409
    expect(page.get_by_text('状态冲突', exact=False)).to_be_visible()
    assert len(case.fetch('dag')['nodes']) == 4


def exercise(case, check, browser, out):
    try:
        case.setUp()
        bundle = patch.object(dashboard_react, 'BUNDLE_ROOT', Path(sys.argv[1]).resolve())
        bundle.start()
        case.addCleanup(bundle.stop)
        assert case.root.resolve().is_relative_to(Path.cwd())
        page = browser.new_page(viewport={'width': 1440, 'height': 900}, color_scheme='dark')
        page.set_default_timeout(9000)
        page.context.add_cookies([{'name': 'operator', 'value': 'fixture', 'url': case.site + '/'}])
        errors, writes = [], []
        page.on('pageerror', lambda err: errors.append(str(err)))
        page.on('response', lambda r: writes.append((r.url.split('/')[-1], r.status)) if r.request.method=='POST' else None)
        response = page.goto(case.site + '/p/default/train')
        print(response.status, response.url, page.title())
        page.get_by_role('button', name='Workflow DAG', exact=True).click()
        expect(page.get_by_role('heading', name='节点编排')).to_be_visible()
        try:
            check(case, page)
            assert not errors and not page.locator('details').count()
            for width in (1440, 1280, 390):
                page.set_viewport_size({'width':width, 'height':900})
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                page.screenshot(path=out/f'{check.__name__}-{width}.png', animations='disabled', full_page=True)
        except Exception:
            print(page.locator('.tw-board').inner_text()[:1450], errors)
            raise
        finally:
            print(check.__name__, writes)
            page.context.close()
    finally:
        case.doCleanups()


if __name__ == '__main__':
    assert __debug__ and all(Path(os.environ[k]).resolve().is_relative_to(Path.cwd()) for k in ('HOME','TMPDIR','HERMES_HOME'))
    out = Path('controls')
    out.mkdir()
    with sync_playwright() as pw:
        chromium = pw.chromium.launch()
        try:
            exercise(SinglePreparationTests(), single, chromium, out)
            exercise(PreviewTests(), workflow, chromium, out)
        finally:
            chromium.close()
