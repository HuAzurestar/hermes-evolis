from contextlib import ExitStack
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from evolis.dashboard import DashboardServer
from evolis.updates import Release


class DashboardUpdateTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        folder = stack.enter_context(TemporaryDirectory())
        self.release = Release('0.3.1', 'a' * 40)
        self.older = Release('0.1', 'b' * 40)
        with patch('evolis.updates.package_version', return_value='0.2.2'):
            self.server = stack.enter_context(DashboardServer(0, Path(folder)))
        self.check = stack.enter_context(patch('evolis.updates.check_releases', return_value={
            'preview': self.release, 'stable': self.older,
        }))
        self.install = stack.enter_context(patch('evolis.updates.apply_release', return_value=None))
        stack.enter_context(patch('evolis.updates.assert_managed_tool'))
        stack.enter_context(patch('evolis.updates.package_version', return_value='0.2.2'))
        stack.enter_context(patch('evolis.updates.remote_version', return_value=self.release.version))
        thread = Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.shutdown)

    def request(self, path, *, body=None, **headers):
        conn = HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
        try:
            conn.request('GET' if body is None else 'POST', path, body, headers)
            response = conn.getresponse()
            return response.status, response.read().decode('utf-8')
        finally:
            conn.close()

    def until(self, text):
        end = monotonic() + 5
        page = ''
        while monotonic() < end:
            status, page = self.request('/updates')
            if status == 200 and text in page:
                return page
            sleep(0.02)
        self.fail(f'Missing {text!r} in {page}')

    def submit(self, *, origin=None, **changes):
        fields = {'channel': 'preview', 'tag': self.release.tag, 'commit': self.release.commit,
                  'token': self.server.update_check.token, **changes}
        return self.request('/updates/install', body=urlencode(fields),
                            Origin=self.server.url if origin is None else origin,
                            **{'Content-Type': 'application/x-www-form-urlencoded'})[0]

    def test_check_then_update_single_flight_without_downgrade(self):
        self.assertNotIn('更新到预览版', self.request('/updates')[1])
        self.check.assert_not_called()
        self.assertEqual(self.request('/updates?check=1')[0], 200)
        page = self.until('更新到预览版')
        self.assertNotIn('更新到稳定版', page)
        self.assertNotIn('最新热测', page)
        self.assertEqual(self.submit(channel='stable', tag=self.older.tag, commit=self.older.commit), 409)
        self.install.assert_not_called()
        running, unblock = Event(), Event()

        def install(release):
            running.set()
            unblock.wait(5)
            return None

        self.install.side_effect = install
        try:
            self.assertEqual(self.submit(), 200)
            self.assertTrue(running.wait(3))
            self.assertEqual(self.request('/requests')[0], 200)
            self.assertEqual(self.submit(), 409)
        finally:
            unblock.set()
        self.assertIn('0.2.2', self.until('已更新 CLI'))
        self.assertEqual(self.submit(), 409)
        self.install.assert_called_once_with(self.release)

    def test_only_accepts_explicit_local_request_for_the_checked_revision(self):
        self.assertEqual(self.request('/updates/install')[0], 404)
        self.request('/updates?check=1&test=1')
        self.until('没有高于当前 develop')
        self.check.assert_called_once_with(include_test=True)
        self.assertEqual(self.submit(origin='https://example.test'), 403)
        self.assertEqual(self.submit(token='wrong'), 403)
        self.assertEqual(self.submit(commit='c' * 40), 409)
        self.assertEqual(self.request('/updates/install', body='not-a-form', Origin=self.server.url)[0], 400)
        self.install.assert_not_called()

    def test_release_change_requires_fresh_check(self):
        self.request('/updates?check=1')
        self.until('更新到预览版')
        self.check.return_value = {'preview': Release('0.3.1', 'c' * 40)}
        self.assertEqual(self.submit(), 200)
        self.until('版本或当前安装已变化')
        self.install.assert_not_called()

    def test_disabled_button_stays_visible_when_only_equal_or_older_releases_exist(self):
        same = Release('0.2.2', 'c' * 40)
        self.check.return_value = {'stable': self.older, 'preview': same}
        disabled = '<button type="button" disabled>更新 CLI</button>'
        self.assertIn(disabled, self.request('/updates')[1])
        self.request('/updates?check=1&test=1')
        page = self.until('没有比当前运行版本更新的可用版本')
        self.assertIn(disabled, page)
        self.assertNotIn('action="/updates/install"', page)
        self.assertEqual(self.submit(tag=same.tag, commit=same.commit), 409)
        self.install.assert_not_called()
