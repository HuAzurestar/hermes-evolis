"""Local only: run with pinned POLA-246 src/tests on PYTHONPATH; never accepts a site URL."""
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from test_train_preview import PreviewTests

from evolis.contracts.train_board import AssemblySelection, AssemblyTail, AssemblyView
from evolis.surfaces.dashboard import dashboard_react


def run(case, page, out, trace):
    base = case.server.url
    assert urlsplit(base).hostname == '127.0.0.1'
    errors = []
    page.set_default_timeout(5500)
    page.on('pageerror', lambda exc: errors.append(str(exc)))

    def only_local(route):
        req = route.request
        if req.method != 'GET' or not req.url.startswith(base + '/'):
            errors.append(req.method + ' rejected')
            route.abort()
            return
        route.continue_()

    def snap(name):
        assert not errors, errors
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        assert not page.locator('details, .tw-board fieldset').count()
        page.screenshot(path=out / (name + '.png'), full_page=True, animations='disabled')

    def button(label):
        return page.get_by_role('button', name=label, exact=True)

    def refresh(label):
        with page.expect_response(lambda r: '/train/assembly?' in r.url):
            button('刷新看板').click()
        expect(page.get_by_text(label, exact=False).first).to_be_visible()

    page.route('**/*', only_local)
    page.on('response', lambda r: trace.append([urlsplit(r.url).path, r.status]) if '/train/' in r.url else None)
    # This backend predates the /train HTML route. Use the 241 SPA via its Runs entry.
    page.goto(base + '/p/default/runs')
    page.get_by_role('link', name='Train', exact=True).click()
    before = case.fleet.storage.snapshot()
    button('只读看板').click()
    expect(page.get_by_text('双方均为空', exact=False)).to_be_visible()
    assert before == case.fleet.storage.snapshot()
    heat, promote = case.pair(1)
    _, prior = case.pair(2)
    refresh('有序首批一致')
    expect(page.locator('.tw-node-list article')).to_have_count(4)
    expect(page.get_by_text('热测标签', exact=True)).to_have_count(2)
    expect(page.get_by_text('落地 SHA', exact=True)).to_have_count(0)
    case.post(case.change('set_policy', node_id=prior, generation=1, priority=10, no_pack=False))
    refresh('顺序不同 · 检查优先级')
    comparison = page.get_by_role('region', name='有序首批对比')
    assert comparison.locator('dd').first.inner_text() == f'{2:032x} → {1:032x}'
    assert comparison.locator('dd').nth(1).inner_text() == f'{1:032x} → {2:032x}'
    assert not comparison.locator('button').count()
    case.post(case.change('set_deps', node_id=promote, generation=1, after=[heat, prior]))
    snapshot = case.fleet.storage.snapshot()
    refresh('首批冲突')
    expect(page.get_by_text('等待前驱落地 · 检查下方未落地前驱')).to_be_visible()
    expect(page.locator('dt').filter(has_text='未落地').locator('+ dd')).to_have_text(prior)
    assert snapshot == case.fleet.storage.snapshot()
    snap('dependency-conflict')
    case.fleet.set_pause(case.fleet.read().revision, paused=True, reason='fixture')
    refresh('首批暂不可比')
    expect(page.get_by_text('不可核实', exact=True)).to_be_visible()
    page.set_viewport_size({'width': 390, 'height': 844})
    snap('paused-mobile')
    page.set_viewport_size({'width': 1440, 'height': 900})
    old = AssemblyView.model_validate(case.fetch('assembly')).model_dump(mode='json')
    case.fleet.set_pause(case.fleet.read().revision, paused=False, reason='')
    snapshot = case.fleet.storage.snapshot()
    # Intercept just one older, DTO-validated snapshot and prove stale data disappears.
    page.route('**/train/assembly?target=develop', lambda route: route.fulfill(json=old), times=1)
    refresh('快照版本或凭据不一致')
    assert not page.locator('.tw-node-list').count()
    refresh('首批冲突')
    view = AssemblyView.model_validate(case.fetch('assembly')).model_dump(mode='json')
    car = view['batches'][0]['cars'][0]
    previous = {k: v for k, v in view.items() if k != 'first_batch_comparison'}
    page.route('**/train/assembly?target=develop', lambda route: route.fulfill(json=previous), times=1)
    refresh('接口未返回对比')
    refresh('首批冲突')

    # Synthetic history responses only; never install these records in the queue.
    operation, pack, promotion = 'a'*32, 'b'*32, 'c'*32
    sources = [car['source_run_id'], f'{1:032x}']
    other = dict(car, node_id=promote, source_run_id=sources[1], head_sha='4'*40, fixed_tag='test-heat')
    receipt = dict(operation_id=operation, target='develop', pack_id='d'*32,
                   pack_run_id=pack, promotion_run_id=promotion, queue_revision=9,
                   manifest_digest='d'*64, selection_digest='e'*64, source_run_ids=sources,
                   base_sha='1'*40, head_sha='2'*40, tree_sha='3'*40, version='fixture-target',
                   status='completed', reason=None, merge_sha='5'*40, smoke_status='passed', rollback_merge_sha=None)
    selection = dict(schema_id='train.selection.v1', dispatch_receipt=receipt, target='develop',
                     operation_id=operation, pack_run_id=pack, plan_id='6'*64, base_sha='1'*40,
                     cars=[car,other], queue_revision=5, selection_revision=7, current_revision=11,
                     stale=True, dispatchable=False)
    entry = page.get_by_role('textbox', name='操作 ID')
    entry.fill('not-an-id')
    expect(button('查询历史')).to_be_disabled()
    entry.fill(operation)

    def query(changes, text):
        dto = AssemblySelection.model_validate(dict(selection, dispatch_receipt=receipt | changes))
        def answer(route):
            assert route.request.method == 'GET'
            route.fulfill(json=dto.model_dump(mode='json'))
        page.route('**/train/assembly/' + operation, answer, times=1)
        button('查询历史').click()
        expect(page.get_by_text(text, exact=False).first).to_be_visible()

    query({}, '已落地 · 冒烟通过')
    expect(page.get_by_text('原选择已过期', exact=False)).to_be_visible()
    expect(page.get_by_role('link', name=promotion)).to_have_attribute('href', '/p/default/runs/' + promotion)
    snap('synthetic-history')
    query({'source_run_ids': sources[::-1]}, '身份不符')
    expect(page.get_by_text('已落地 · 冒烟通过')).to_have_count(0)
    query({'status':'rollback_reconciled', 'smoke_status':'failed', 'rollback_merge_sha':'7'*40}, '失败已回滚')
    entry.fill('9'*32)
    expect(page.get_by_text('失败已回滚', exact=False)).to_have_count(0)
    button('查询历史').click()
    expect(page.get_by_text('选择记录缺失', exact=False)).to_be_visible()
    # Distinct pins for a synthetic occupied front and reserved tail. A later
    # preview cannot stand in for either selection. No real admission is attempted.
    front_ids = ['8'*32, '9'*32]
    bound = dict(receipt, status='promotion_bound', reason='awaiting_promotion_outcome',
                 merge_sha=None, smoke_status=None, source_run_ids=front_ids)
    slot = dict(dispatch_receipt=bound, train_id=bound['pack_id'], pack_run_id=pack,
                promotion_run_id=promotion, phase='pending_promotion', source_run_ids=front_ids,
                base_sha=bound['base_sha'], manifest_digest=bound['manifest_digest'],
                approval_ref=None, await_state=None, integration_test=None)
    pin = {k:view[k] for k in ('revision','target','target_epoch','queue_revision','paused')}
    tail = AssemblyTail.model_validate(dict(**pin, schema_id='train.assembly-tail.v1',
        reservation_revision=14, dispatch_slot=slot, dispatchable=False,
        reservation=dict(operation_id='3'*32, pack_run_id='4'*32, selection_revision=8,
                         plan_id='e'*64, base_sha='1'*40, cars=[dict(car,source_run_id='5'*32),
                                                            dict(other,source_run_id='6'*32)])))
    held = dict(view['first_batch_comparison'], status='unavailable',queue_source_run_ids=None,
                reason='tail_reserved',suggested_action='inspect_tail')
    active = AssemblyView.model_validate(dict(view, dispatch_slot=slot, first_batch_comparison=held))
    page.route('**/train/assembly?target=develop', lambda route: route.fulfill(json=active.model_dump(mode='json')), times=1)
    page.route('**/train/assembly-tail?target=develop', lambda route: route.fulfill(json=tail.model_dump(mode='json')), times=1)
    refresh('后车预留 r14')
    expect(page.get_by_text('已绑定晋级 · 等待结果')).to_be_visible()
    expect(page.get_by_text('已落地 · 冒烟通过')).to_have_count(0)
    snap('synthetic-front-tail')
    refresh('首批冲突')
    expect(page.get_by_text('后车预留 r14', exact=False)).to_have_count(0)
    assert not errors, errors
    assert case.fleet.storage.snapshot() == snapshot


def main():
    assert __debug__ and all(Path(os.environ[k]).resolve().is_relative_to(Path.cwd())
                             for k in ('HOME','HERMES_HOME','TMPDIR'))
    bundle, out = map(lambda arg: Path(arg).resolve(), sys.argv[1:])
    assert out.is_relative_to(Path.cwd()) and (bundle/'index.html').is_file()
    out.mkdir()
    case = PreviewTests()
    trace = []
    try:
        case.setUp()
        assert case.root.resolve().is_relative_to(Path.cwd())
        with patch.object(dashboard_react, 'BUNDLE_ROOT', bundle), sync_playwright() as pw:
            browser = pw.chromium.launch(channel='chrome', args=['--disable-background-networking'])
            page = browser.new_page(viewport={'width':1440,'height':900}, service_workers='block',color_scheme='dark')
            try:
                run(case, page, out, trace)
            except Exception:
                print(page.locator('body').inner_text()[:950])
                raise
            finally:
                browser.close()
    finally:
        case.doCleanups()
        (out/'trace.json').write_text(json.dumps(trace,indent=2)+'\n')
    print('PASS: synthetic SQLite, GET only, empty/aligned/conflict/paused, old/mixed views, synthetic history, rollback and wrong order')


if __name__ == '__main__':
    main()
