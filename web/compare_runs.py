"""Compare two bundles on one loopback Dashboard. Use only disposable seeded Runs."""
import argparse
import json
from math import ceil
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

from playwright.sync_api import sync_playwright
from test_runs_desk import observe, seed
from test_workbench_browser import bundle_root, runtime

from evolis.surfaces.dashboard import dashboard_react


def elapsed(start):
    return round((perf_counter() - start) * 1000, 2)


def sample(browser, url, targets, before, screenshot, proxy):
    page = browser.new_page(viewport={'width': 1600, 'height': 1000}, color_scheme='dark')
    page.set_default_timeout(10000)
    calls = []
    observe(page, calls)
    if proxy:
        page.context.add_cookies([{'name': 'operator', 'value': 'fixture', 'url': proxy + '/'}])
    try:
        start = perf_counter()
        response = page.goto(url, wait_until='commit')
        if response.status != 200:
            raise AssertionError(response.status)
        page.locator('tbody tr').nth(10).wait_for()
        first = elapsed(start)
        if not before:
            page.locator('.run-pane[data-ready=true]').wait_for()
        initial = elapsed(start)
        if screenshot:
            page.screenshot(path=str(screenshot))
        first_calls = list(calls)
        start = perf_counter()
        page.reload(wait_until='commit')
        page.locator('tbody tr').nth(10).wait_for()
        warm_list = elapsed(start)
        if not before:
            page.locator('.run-pane[data-ready=true]').wait_for()
        if not before and any(path.count('/') == 1 for _, path in calls):
            raise AssertionError('Unexpected full detail on first paint')
        times = []
        for i, (rid, _) in enumerate(targets):
            scope = 'nav[aria-label="Switch Run"] li' if before and i else 'tbody'
            link = page.locator(f'{scope} a[href*="/runs/{rid}"]').first
            link.wait_for()
            start = perf_counter()
            link.evaluate('el=>el.click()')
            if before:
                page.locator(f'nav a[aria-current="page"][href*="/runs/{rid}"]').wait_for()
                page.get_by_text('Checkout progress', exact=True).wait_for()
                page.locator('[aria-label="Run details"]').wait_for()
            else:
                page.locator(f'.run-pane[data-ready=true][data-run="{rid}"]').wait_for()
            times.append(elapsed(start))
        if not before and any(path.count('/') == 1 for _, path in calls):
            raise AssertionError('Unexpected eager detail')
        if not before:
            page.locator('.run-pane').get_by_text('Actions & input', exact=True).evaluate('el=>el.click()')
        page.get_by_text('Select the release scope', exact=True).first.wait_for()
        action_ms = elapsed(start)
        resources = page.evaluate("() => performance.getEntriesByType('resource').filter(r=>r.name.includes('/api/v1/')&&r.name.includes('/runs')).map(r=>({route:new URL(r.name).pathname.split('/runs')[1]||'list',ms:r.duration,bytes:r.encodedBodySize}))")
        if any(method != 'GET' or (not before and path.count('/') == 1 and path != f'/{rid}') for method, path in calls):
            raise AssertionError('Unexpected write or eager detail')
        return dict(first_list_ms=first, warm_list_ms=warm_list, initial_ms=initial, switch_ms=times, initial_calls=first_calls, calls=calls, action_ms=action_ms, resources=resources)
    finally:
        page.close()


def stats(values):
    return {'n': len(values), **{f'p{q}': sorted(values)[ceil(q * len(values) / 100) - 1] for q in (50, 95)}}


def compare(old, output, repeats, use_proxy=False):
    output.mkdir(parents=True, exist_ok=True)
    fixture = runtime.CombinedDashboardTests()
    fixture.setUp()
    try:
        targets, other = seed(fixture.root / 'profiles' / 'evolis')
        # Start both measured sequences on the same selection. Each switch targets a different Run.
        proxy = fixture.browser_site(fixture.root, True) if use_proxy else None
        url = (proxy or fixture.server.url) + '/p/evolis/runs?selected=' + targets[0][0]
        cases = targets[1:] + [(other, ''), targets[0]]
        results = {'before': [], 'after': []}
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                for i in range(repeats):
                    for key in list(results)[::(-1 if i % 2 else 1)]:
                        root = old if key == 'before' else bundle_root()
                        with patch.object(dashboard_react, 'BUNDLE_ROOT', root):
                            shot = output / f'{key}.png' if i == 0 else None
                            results[key].append(sample(browser, url, cases, key == 'before', shot, proxy))
            finally:
                browser.close()
        report = {'url': url.split('?')[0], 'status': 200, 'proxy': use_proxy, 'chromium': browser.version, 'runs': 11, 'workflow_count': 2,
                  'notes': 'Loopback, fresh page contexts, alternating bundles, nearest rank. '
                           'First list: 11 DOM rows. Switch: click through visible selected summary. '
                           'Before navigates to Trace; after stays in the list. Includes Playwright wait overhead.',
                  'samples': results, 'stats': {}}
        for name, rows in results.items():
            report['stats'][name] = {'first_list_ms': stats([r['first_list_ms'] for r in rows]),
                                     'warm_list_ms': stats([r['warm_list_ms'] for r in rows]),
                                     'initial_ms': stats([r['initial_ms'] for r in rows]),
                                     'action_ms': stats([r['action_ms'] for r in rows]),
                                     'switch_ms': stats([v for r in rows for v in r['switch_ms']])}
        (output / 'comparison.json').write_text(json.dumps(report, indent=2))
        print(report['stats'])
    finally:
        fixture.doCleanups()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('baseline', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--repeats', type=int, default=10)
    parser.add_argument('--proxy', action='store_true')
    args = parser.parse_args()
    compare(args.baseline.resolve(), args.output, args.repeats, args.proxy)
