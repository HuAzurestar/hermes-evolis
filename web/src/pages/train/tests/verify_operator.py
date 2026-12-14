"""Exercise the shipped Train route on disposable Dashboard and operator sites.

Use disposable HOME/HERMES_HOME/TMPDIR; PYTHONPATH points at matching tests.
Run python verify_operator.py FRESH_OUTPUT BUNDLE. Never connects to a shared site.
"""
import os
import sys
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

import test_dashboard_api_runtime as runtime
from playwright.sync_api import expect, sync_playwright

from evolis.surfaces.dashboard import dashboard_react
from evolis.surfaces.train_control import TrainControl
from evolis.workflows.merge_train.planning import Car
from evolis.workflows.merge_train.queue import RunNode


def seed(fleet):
    solo, left, right, future = ids = [key.ljust(32, '0') for key in ('255', '251', '230', 'abc')]
    for rev, run in enumerate(ids[:3]):
        suffix = f'20261213000000-{run[:3]}'
        car = Car('release-' + suffix, run.ljust(40, '0'), fixed_tag='0.3.46.' + suffix.replace('-', '.'))
        fleet.add(rev, RunNode(run, car, after=(solo,) if run == left else (),
                               no_pack=run == solo, status='completed'))
    fleet.add(3, RunNode(future, None, after=(left, right), placeholder=True))
    return ids


def check(case, browser, out):
    control = TrainControl(case.root, 'develop')
    solo, left, right, future = seed(control.fleet)
    assert control.read('plan')['batches'] == [[solo], [left, right]]
    errors, posts, reads = [], [], []
    for operator in (False, True):
        site = case.browser_site(case.root, operator)
        page = browser.new_page(viewport={'width': 1440, 'height': 900})
        page.on('pageerror', lambda error: errors.append(str(error)))
        if operator:
            page.context.add_cookies([{'name': 'operator', 'value': 'fixture', 'url': site + '/'}])

        def observe(response, site=site):
            request = response.request
            path = urlsplit(request.url).path
            if '/train/' in path:
                assert request.url.startswith(site + '/api/v1/profiles/default/train/')
                assert request.url.endswith('?target=develop')
                leaf = path.split('/')[-1]
                if request.method == 'POST':
                    posts.append((leaf, request.post_data_json['revision'], response.status))
                else:
                    reads.append(leaf)

        page.on('response', observe)
        train_url = site + '/p/default/train'
        if operator:
            assert page.goto(site + '/p/default/runs').status == 200
            page.evaluate("""() => {
                window.sameTrainDocument = true;
                window.trainTimes = {};
                document.addEventListener('click', () => {
                    const start = performance.now();
                    const observer = new MutationObserver(() => {
                        for (const [key, selector] of Object.entries({shell:'.train-desk', queue:'.tw-tile', batches:'.tw-group'})) {
                            if (document.querySelector(selector)) window.trainTimes[key] ??= performance.now() - start;
                        }
                        if (window.trainTimes.batches) observer.disconnect();
                    });
                    observer.observe(document.body, {childList:true, subtree:true});
                }, {once:true, capture:true});
            }""")
            page.get_by_role('link', name='Train', exact=True).click()
            expect(page).to_have_url(train_url)
            assert page.evaluate('window.sameTrainDocument')
        else:
            assert page.goto(train_url).status == 200
        expect(page.get_by_role('link', name='Train', exact=True)).to_have_attribute('aria-current', 'page')
        expect(page.locator('.tw-group')).to_have_count(2)
        assert page.locator('[data-lane="2"]').count() == 1
        assert page.locator('[data-edge="dependency"]').count() == 3
        assert page.locator('[data-edge="member"]').count() == 4
        assert page.locator('details').count() == 0
        if not operator:
            assert page.locator('fieldset:disabled').count() == 1 and not posts
            observed = len(reads)
            page.get_by_role('button', name='模拟演示', exact=True).click()
            assert '非真实验收' in page.locator('.tw-simulation h1').inner_text()
            assert not page.locator('.tw-simulation a, .tw-simulation fieldset').count()
            assert page.locator('.tw-simulation [data-lane="2"]').count() == 1
            page.screenshot(path=out / 'simulation-only.png', animations='disabled', scale='css', full_page=True)
            assert len(reads) == observed and not posts
            page.context.close()
            continue
        print('Operator SPA click to DOM (local ms, one sample):', page.evaluate('window.trainTimes'))

        def button(label, page=page):
            return page.get_by_role('button', name=label, exact=True)

        for width, height, scheme in [(1440, 900, 'light'), (1280, 800, 'dark'), (390, 844, 'light')]:
            page.set_viewport_size({'width': width, 'height': height})
            page.emulate_media(color_scheme=scheme)
            assert page.evaluate('getComputedStyle(document.documentElement).colorScheme') == scheme
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            assert page.locator('.tw-tile').first.bounding_box()['width'] > 100
            if width == 390:
                track = page.locator('.tw-scroll')
                track.evaluate('(s) => {s.scrollLeft=s.scrollWidth}')
                expect(page.locator('[data-lane="3"]').first).to_be_in_viewport()
                track.evaluate('(s) => {s.scrollLeft=0}')
            page.screenshot(path=out / f'train-{width}.png', animations='disabled', scale='css', full_page=True)
        page.set_viewport_size({'width': 1440, 'height': 900})
        button('发车组装台').click()
        assert page.locator('.train-batch').count() == 2
        assert solo[:8] in page.locator('.train-batch').first.inner_text()
        for run in (left, right):
            assert run[:8] in page.locator('.train-batch').last.inner_text()
        assert 'Prepack blocked' in page.locator('.train-batch').last.inner_text()
        page.screenshot(path=out / 'assembly.png', animations='disabled', scale='css', full_page=True)
        page.locator('.train-batch button').last.click()
        assert right in page.locator('.workbench-context').inner_text()
        page.locator('.train-batch button').first.click()
        assert solo in page.locator('.workbench-context').inner_text()
        button('Policy').click()
        assert page.locator('fieldset input[type=number]').input_value() == str(control.read('config')['max_pack_size'])
        button('依赖 DAG').click()
        assert page.locator('.train-node').count() == 4
        page.screenshot(path=out / 'dag.png', animations='disabled', scale='css', full_page=True)
        expect(page.locator('.train-membership')).to_have_count(1)
        button('Dependencies').click()
        expect(page.locator('.train-membership')).to_have_count(0)
        button('Batches').click()
        expect(page.locator('svg path[marker-end]')).to_have_count(0)
        button('Focus').click()
        expect(page.locator('.train-node')).to_have_count(2)
        button('All').click()
        page.locator('fieldset input:not([type])').fill('Isolated rehearsal')
        button('Pause train').click()
        button('Cancel').click()
        assert control.read('config')['revision'] == 4 and not posts
        button('Pause train').click()
        button('Confirm change').click()
        expect(page.locator('.train-desk').get_by_role('status')).to_contain_text('Verified at revision 5')
        assert control.read('config')['paused']
        button('Resume train').click()
        button('Confirm change').click()
        expect(page.locator('.train-desk').get_by_role('status')).to_contain_text('Verified at revision 6')
        assert not control.read('config')['paused']
        page.get_by_role('button', name=right).click()
        page.get_by_label('Predecessor for', exact=False).select_option(solo)
        button('Add dependency').click()
        button('Confirm change').click()
        expect(page.locator('.train-desk').get_by_role('status')).to_contain_text('Verified at revision 7')
        assert control.read('graph')['dag']['nodes'][2]['after'] == [solo]
        expect(page.locator('svg path[marker-end]')).to_have_count(4)
        button('Group same prerequisites').click()
        expect(page.locator('.train-table tbody tr')).to_have_count(3)
        page.locator('fieldset input:not([type])').fill('Stale intent')
        button('Pause train').click()
        control.fleet.set_pause(7, paused=True, reason='Concurrent change')
        button('Confirm change').click()
        expect(page.locator('.train-desk').get_by_role('status')).to_contain_text('Revision conflict')
        expect(page.get_by_text('Concurrent change')).to_be_visible()
        assert control.read('config')['revision'] == 8
        assert control.read('config')['pause_reason'] == 'Concurrent change'
        assert control.read('plan')['batches'] == [[solo], [left, right]]
        button('Policy').click()
        page.get_by_label('Maximum batch size').fill('2')
        button('Review limit').click()
        button('Confirm change').click()
        expect(page.locator('.train-desk').get_by_role('status')).to_contain_text('Verified at revision 9')
        assert control.read('config')['max_pack_size'] == 2
        button('Plan node').click()
        page.get_by_label('Planned node ID').fill('d' * 32)
        page.get_by_label('Priority', exact=False).fill('20')
        page.get_by_label('no_pack · solo only').check()
        button('Review node').click()
        button('Confirm change').click()
        expect(page.locator('.train-desk').get_by_role('status')).to_contain_text('Verified at revision 10')
        planned = control.read('graph')['dag']['nodes'][-1]
        assert planned['run_id'] == 'd' * 32 and planned['source_run_id'] is None
        assert planned['priority'] == 20 and planned['no_pack']
        # Only external source registration is stubbed for these two actions.
        for revision, label, key in [(10, 'Add Run', 'e'), (11, 'Bind Run', 'f')]:
            if label == 'Bind Run':
                page.get_by_role('button', name='d' * 32).click()
            button(label).click()
            page.get_by_label('Source Run ID').fill(key * 32)
            button('Review node').click()
            with patch('evolis.surfaces.train_control.register_source',
                       return_value=RunNode(key * 32, None)) as register:
                button('Confirm change').click()
                expect(page.locator('.train-desk').get_by_role('status')).to_contain_text(
                    f'Verified at revision {revision + 1}')
                register.assert_called_once()
                assert register.call_args.args[2] == key * 32
        bound = control.read('graph')['dag']['nodes']
        assert not any(node['run_id'] == 'd' * 32 for node in bound)
        assert any(node['source_run_id'] == 'f' * 32 and node['priority'] == 20 and node['no_pack'] for node in bound)
        assert page.reload().status == 200
        expect(page.locator('.tw-group')).to_have_count(2)
        assert page.locator('[data-lane="0"]').count() == 6
        button('发车组装台').click()
        blockers = page.get_by_role('heading', name='Queue admission blockers')
        blockers.scroll_into_view_if_needed()
        expect(blockers).to_be_in_viewport()
        page.context.close()
    assert posts == [('pause', 4, 200), ('pause', 5, 200), ('graph', 6, 200), ('pause', 7, 409),
                     ('config', 8, 200), ('graph', 9, 200), ('graph', 10, 200), ('graph', 11, 200)], posts
    assert set(reads) == {'graph', 'queue', 'plan', 'config'}, reads
    assert min(reads.count(leaf) for leaf in set(reads)) >= 11, reads
    assert not errors, errors
    print('PASS: /p/default/train, SPA, reload, direct read-only, operator proxy, 255 | 251+230, cancel, pause/resume, dep, stale conflict, config, plan, add/attach (fixture sources)')
    print('GETs:', len(reads), 'POSTs (endpoint, revision, status):', posts, 'final revision: 12')


if __name__ == '__main__':
    assert __debug__ and (Path(sys.argv[2])/'index.html').is_file()
    assert all(Path(os.environ[k]).resolve().is_relative_to(Path.cwd()) for k in ('HOME','HERMES_HOME','TMPDIR'))
    output = Path(sys.argv[1]).resolve()
    assert output.is_relative_to(Path.cwd())
    output.mkdir(parents=True, exist_ok=False)
    fixture = runtime.CombinedDashboardTests()
    try:
        fixture.setUp()
        with (patch.object(dashboard_react, 'BUNDLE_ROOT', Path(sys.argv[2]).resolve()),
              patch.object(runtime.updates, 'check_releases', return_value=runtime.RELEASES),
              sync_playwright() as playwright):
            chromium = playwright.chromium.launch(channel=os.getenv('TRAIN_BROWSER_CHANNEL'))
            try:
                print('Chromium', chromium.version)
                check(fixture, chromium, output)
            finally:
                chromium.close()
    finally:
        fixture.doCleanups()
