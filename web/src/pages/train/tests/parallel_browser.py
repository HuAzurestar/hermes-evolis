"""On a disposable Profile only: lose the browser connection and restart its daemon.

Use the installed candidate and the tests/ helpers. Source deliveries, GitHub
and smoke inputs are fixtures; no production Git ref or approval is involved.
"""

import json
import sys
import tempfile
from http import HTTPStatus
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

import test_dashboard_react as react
import test_train_parallel_pairs as pairs
from playwright.sync_api import expect, sync_playwright

from evolis.surfaces.daemon.lifecycle import daemon_sample, daemon_status, start_daemon, stop_daemon
from evolis.surfaces.dashboard import dashboard_react
from evolis.surfaces.train_board import TrainBoard

__all__: list[str] = []


def require(value, reason):
    if not value:
        raise AssertionError(reason)


class Recovery(pairs.ParallelPairsTests):
    trace: dict

    def restart(self):
        before = self.pack.fleet.storage.snapshot()
        require(self.root.parent.parent == Path(tempfile.gettempdir()).resolve(), 'not isolated')
        require(daemon_status(self.root) == 'stopped', 'unexpected owner')
        pids = []
        for _ in range(2):
            try:
                require(start_daemon(self.root) == 'running', 'daemon unavailable')
                pid = daemon_sample(self.root).pid
                require(pid and pid not in pids, 'expected a new daemon')
                pids.append(pid)
                require(self.pack.fleet.storage.snapshot() == before, 'restart mutated queue or dispatch')
            finally:
                stop_daemon(self.root)
            require(daemon_status(self.root) == 'stopped', 'daemon not stopped')
        self.trace['daemon_pids'] = pids

    def reopen(self):
        super().reopen()
        train, = TrainBoard.fleet(self.root, train_id='default-develop')['trains']
        receipt = train['dispatch_receipt']
        self.trace['receipts'].append(receipt)
        page = self.page
        info = page.locator('.v10-info')
        if receipt['status'] == 'promotion_bound':
            self.trace['queued'] = self.pack.request
            self.restart()
            response = page.goto(self.pack.site + '/p/default/train?train=default-develop&node=' + self.pack.ids[0])
            require(response and response.status == HTTPStatus.OK, 'no Train page')
            expect(info).to_contain_text(receipt['pack_id'])
            expect(info).to_contain_text('已绑定晋级')
            expect(page.locator('[data-lane="2"]')).to_have_count(2)
            page.context.set_offline(True)
            require(not page.evaluate('navigator.onLine'), 'browser still online')
        else:
            if not page.evaluate('navigator.onLine'):
                expect(info).to_contain_text('已绑定晋级')
                with page.expect_response(lambda r: r.url.endswith('/train/fleet') and r.status == HTTPStatus.OK):
                    page.context.set_offline(False)
            else:
                page.goto(self.pack.site + '/p/default/train?train=default-develop&node=' + self.pack.ids[-1])
            expect(info).to_contain_text(receipt['merge_sha'])
            expect(info).to_contain_text('冒烟 passed')
            expect(page.locator('[data-lane="2"]')).to_have_count(2)
        expect(info.get_by_role('link', name='查看晋级 Run →')).to_have_attribute(
            'href', self.pack.site.removeprefix(self.origin) + '/p/default/runs?selected='
            + receipt['promotion_run_id'] + '&train=default-develop')
        page.screenshot(path=self.out / f"step-{len(self.trace['receipts'])}.png")

    def exercise(self, browser, out):
        self.out = out
        site = self.pack.site
        parsed = urlsplit(site)
        require(parsed.hostname == '127.0.0.1', 'not a loopback fixture')
        self.origin = parsed.scheme + '://' + parsed.netloc
        self.trace = dict(site=site, chromium=browser.version, receipts=[], writes=[], errors=[],
                          scope='isolated local Git; source, Actions and smoke fixtures, no live approval')
        page = self.page = browser.new_page(service_workers='block')
        page.context.add_cookies([dict(name='operator', value='fixture', url=site + '/')])
        page.on('pageerror', lambda error: self.trace['errors'].append(str(error)))
        page.on('request', lambda req: self.trace['writes'].append(req.method) if req.method != 'GET' else None)
        page.route('**/*', lambda route: route.continue_() if route.request.url.startswith(site + '/')
                   and route.request.method == 'GET' else route.abort())
        page.set_default_timeout(8000)
        try:
            self.test_pk701_in_flight_while_pk702_assembles_then_revalidates()
            require(not self.trace['writes'] and not self.trace['errors'], 'unexpected browser activity')
            self.trace['passed'] = True
        finally:
            (out / 'trace.json').write_text(json.dumps(self.trace, indent=2) + '\n', encoding='utf-8')
            page.context.close()


def main():
    out = Path(sys.argv[1]).resolve()
    out.mkdir()
    case = Recovery()
    try:
        case.setUp()
        with patch.object(dashboard_react, 'BUNDLE_ROOT', react.PACKAGED_BUNDLE), sync_playwright() as api:
            browser = api.chromium.launch()
            try:
                case.exercise(browser, out)
            finally:
                browser.close()
    finally:
        case.doCleanups()


if __name__ == '__main__':
    main()
