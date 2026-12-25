"""POLA-274 / 3. Real local Dashboard, Gateway and SQLite; fixture pins, no dispatch."""
import hashlib
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

import test_dashboard_api_runtime as runtime
from playwright.sync_api import expect, sync_playwright
from test_fleet_http import FleetHttpTests

from evolis.surfaces import train_control
from evolis.surfaces.dashboard import dashboard_react
from evolis.workflows.merge_train.planning import Car
from evolis.workflows.merge_train.queue import RunNode

ROOT = Path(__file__).resolve().parents[5]
REF = ROOT / 'docs/design/merge-train/v10/Evolis-Train-v10.html'
BUNDLE = ROOT / 'src/evolis/surfaces/dashboard/static/react'
PROJECT = 'c9453ae5-0cee-49b5-a8cd-6b49c98006c7'
SIZES = [(960, 700), (1320, 800), (1920, 1080)]


def seed(case):
    case.fixture.project = PROJECT
    names = ['网关配置持久化', '管理控制台', '连接恢复', '运行轨迹', 'Agent 自动路由', '跨项目通知', '异常诊断', '独立任务']
    for number, title in enumerate(names, 1):
        run = case.fixture.seed(number)
        run['summary'] = title
        suffix = f'{number:03x}'
        for d in run['decisions']:
            if 'result' in d:
                d['result']['policy']['base_branch'] = 'release-20261209000000-' + suffix
                if 'planned_tag' in d['result']:
                    d['result']['planned_tag'] = '0.3.66.20261209000000.' + suffix
        case.fixture.save(run)

    def apply(action, prior=None, **kwargs):
        data = dict(action=action, expected_revision=0, idempotency_key=str(uuid4()), **kwargs)
        if prior:
            data.update(expected_revision=prior['revision'], train_id=prior['train_id'])
        return case.post(data, 'fleet')

    train = apply('create', name='Gateway 一期', projects=[PROJECT], profiles=['default'], target='develop')
    items = case.page()['items']
    assert len(items) == len(names)
    for i, row in enumerate(items[:4]):
        after = [items[j]['run_id'] for j in [[], [0], [0], [1, 2]][i]]
        train = apply('add', train, run_id=row['run_id'], version=row['version'], after=after, no_pack=i == 0)
    apply('resume', train)
    return case.fetch('fleet')['trains'][0]


def register(_, target, run_id):
    assert target == 'develop'
    car = Car('release-20261209000000-' + run_id[-3:], 'a' * 40, fixed_tag='0.3.66.20261209000000.' + run_id[-3:])
    return RunNode(run_id, car, status='completed')


def check(browser, out, w, h, case, record):
    initial = seed(case)
    size = f'{w}x{h}'
    viewport = dict(width=w, height=h)
    ref = browser.new_page(viewport=viewport)
    ref.goto(REF.as_uri())
    page = browser.new_page(viewport=viewport, color_scheme='dark', service_workers='block')
    page.set_default_timeout(6500)
    site = case.site
    assert urlsplit(site).hostname == '127.0.0.1'
    page.context.add_cookies([{'name': 'operator', 'value': 'fixture', 'url': site + '/'}])
    failures, trace, captures = [], [], []
    record[size] = dict(http=trace, screenshots=captures, fixture=initial)
    page.on('pageerror', lambda error: failures.append(str(error)))
    page.route('**/*', lambda route: route.continue_() if route.request.url.startswith(site + '/') else route.abort())

    def observe(response):
        req = response.request
        if '/train/' in req.url:
            assert req.url.startswith(site + '/api/v1/profiles/default/train/')
            entry = dict(method=req.method, path=req.url[len(site):], status=response.status)
            if req.method == 'POST':
                entry['command'] = req.post_data_json
            trace.append(entry)

    page.on('response', observe)

    def button(label):
        return page.get_by_role('button', name=label, exact=True)

    def snap(name, frame):
        assert not failures, failures
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        ref.evaluate('n=>{paused=true;jump(n)}', frame)
        metric = dict(scene=name, frame=frame)
        for tab, key, selector in [(ref, 'reference', '#app main .panel'), (page, 'actual', '.v10')]:
            tab.mouse.move(0, 0)
            tab.evaluate('document.fonts.ready')
            dest = out / f'{size}-{name}-{key}.png'
            tab.screenshot(path=dest, animations='disabled')
            metric[key] = dict(file=dest.name, box=tab.locator(selector).first.bounding_box(),
                               sha256=hashlib.sha256(dest.read_bytes()).hexdigest())
        captures.append(metric)

    try:
        path = site + '/p/default/train'
        assert page.goto(path).status == 200
        page.evaluate('window.originalShell = true')
        tiles = page.locator('[data-lane="0"]')
        expect(tiles).to_have_count(4)
        expect(page.locator('.v10-tabs button')).to_have_count(2)
        expect(page.locator('.tw-scope,.train-desk,.tw-modes')).to_have_count(0)
        expect(page.get_by_role('link', name='Approvals & input')).to_be_visible()
        expect(page.locator('.v10-labels b')).to_have_count(4)
        assert page.locator('.v10-flow').evaluate('el=>el.scrollWidth <= el.clientWidth')
        expect(tiles.first).to_contain_text('网关配置持久化')
        snap('lanes', 37)
        button('依赖 DAG').click()
        nodes = page.locator('.v10-node')
        expect(nodes).to_have_count(4)
        expect(page.locator('path[data-from]')).to_have_count(4)
        nodes.nth(1).click()
        expect(page.locator('.v10-info')).to_contain_text('影响下游')
        assert page.locator('.v10-map').evaluate('el=>el.scrollWidth <= el.clientWidth')
        snap('dag', 21)
        button('聚焦关系').click()
        expect(nodes).to_have_count(3)
        button('显示全部').click()
        button('收起 ×').click()
        button('四泳道').click()
        page.locator('.v10-title').click()
        snap('selector', 1)
        button('＋ 新建列车').click()
        dialog = page.get_by_role('dialog')
        expect(dialog.get_by_label('列车名称')).to_have_value('')
        expect(dialog.locator('select')).to_have_value('')
        expect(dialog.locator('.v10-entry')).to_have_count(5)
        snap('assembly', 7)
        button('取消').click()
        expect(tiles).to_have_count(4)
        assert not [x for x in trace if x['method'] == 'POST']
        page.locator('.v10-title').click()
        button('＋ 新建列车').click()
        dialog.get_by_label('列车名称').fill('Agent 增强 · 二期')
        dialog.get_by_label('关联项目').fill(PROJECT)
        dialog.get_by_label('关联 Profile').fill('default, stage')
        button('保存并停发').click()
        expect(page.locator('.v10-title')).to_contain_text('二期')
        expect(page.locator('.v10-empty')).to_contain_text('default / stage')
        button('＋ 组装列车').click()
        dialog.get_by_label('按项目检索').fill(PROJECT)
        entries = dialog.locator('section:first-child .v10-entry')
        expect(entries).to_have_count(5)
        entries.last.click()
        button('下一页').click()
        expect(entries).to_have_count(3)
        entries.first.click()
        button('上一页').click()
        expect(entries.last).to_have_attribute('aria-pressed', 'true')
        dialog.get_by_label('按工单检索').fill('POLA-6')
        expect(entries).to_have_count(1)
        expect(entries.first).to_contain_text('POLA-6')
        entries.first.click()
        expect(dialog.locator('.v10-chosen button')).to_have_count(1)
        dialog.locator('select').select_option('develop')
        button('保存并停发').click()
        expect(tiles).to_have_count(1)
        expect(page.locator('[data-lane="2"]')).to_have_count(0)
        expect(page.locator('.v10-message')).to_contain_text('新增 1 项')
        rows = case.fetch('fleet')['trains']
        assert initial in rows and len(rows) == 2
        other, = [t for t in rows if t != initial]
        assert other['paused'] and other['target'] == 'develop' and other['nodes'][0]['run_id'] == f'{5:032x}'
        record[size]['draft'] = other
        button('＋ 组装列车').click()
        expect(entries.last).to_be_disabled()
        button('取消').click()
        button('恢复发车').click()
        button('确认恢复').click()
        expect(button('暂停发车')).to_be_enabled()
        button('暂停发车').click()
        button('确认暂停').click()
        expect(button('恢复发车')).to_be_enabled()
        updated = case.fetch('fleet')['trains']
        assert initial in updated and len(updated) == 2
        final, = [x for x in updated if x['train_id'] == other['train_id']]
        assert final['paused'] and final['revision'] == other['revision'] + 2
        record[size]['after_toggle'] = final
        page.locator('.v10-title').click()
        page.locator('.v10-menu button').filter(has_text='Gateway 一期').click()
        expect(tiles).to_have_count(4)
        tiles.first.click()
        page.get_by_role('link', name='在 Runs 中查看开发记录 →').click()
        expect(page.get_by_role('link', name='Runs', exact=True)).to_have_attribute('aria-current', 'page')
        expect(page.locator('.run-pane')).to_have_attribute('data-run', initial['nodes'][0]['run_id'])
        expect(page.get_by_text('独立任务', exact=True).first).to_be_visible()
        page.get_by_role('link', name='关联列车 · Gateway 一期 →').click()
        expect(page.locator('.v10-info')).to_contain_text(initial['nodes'][0]['run_id'])
        assert page.evaluate('window.originalShell')
        posts = [x for x in trace if x['method'] == 'POST']
        assert [x['command']['action'] for x in posts] == ['create', 'edit', 'add', 'resume', 'pause']
        assert len({x['command']['idempotency_key'] for x in posts}) == len(posts)
        assert all(x['command']['train_id'] == other['train_id'] for x in posts[1:])
        assert all(x['status'] == 200 for x in trace) and not failures, (trace, failures)
    except Exception:
        page.screenshot(path=out / 'error.png')
        print(page.locator('body').inner_text()[:1250], failures, trace[-2:])
        raise
    finally:
        page.context.close()
        ref.context.close()


def main():
    assert __debug__ and all(Path(os.environ[k]).resolve().is_relative_to(Path.cwd()) for k in ('HOME', 'HERMES_HOME', 'TMPDIR'))
    out = Path(sys.argv[1]).resolve()
    assert out.is_relative_to(Path.cwd())
    out.mkdir()
    digest = hashlib.sha256(REF.read_bytes()).hexdigest()
    assert digest == 'bf606557cb431c24c690d64b313eb284af4e9c28815ddd8a9f7becf34b8fbe6e'
    with (sync_playwright() as pw,
          patch.object(runtime.updates, 'check_releases', return_value=runtime.RELEASES),
          patch.object(train_control, 'register_source', side_effect=register)):
        browser = pw.chromium.launch(executable_path=os.environ.get('TRAIN_CHROMIUM'))
        record = dict(chromium=browser.version, reference=digest, fixture='isolated; upstream pin fixture; no dispatch')
        for w, h in SIZES:
            case = FleetHttpTests()
            try:
                case.setUp()
                assert case.root.resolve().is_relative_to(Path.cwd())
                with patch.object(dashboard_react, 'BUNDLE_ROOT', BUNDLE):
                    check(browser, out, w, h, case, record)
                print('PASS', w, h, browser.version)
            finally:
                case.doCleanups()
                (out / 'trace.json').write_text(json.dumps(record, ensure_ascii=False, indent=2) + '\n')
        browser.close()


if __name__ == '__main__':
    main()
