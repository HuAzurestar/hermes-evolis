from http.client import HTTPConnection
import os
from pathlib import Path
import socket
import stat
import tempfile
import threading
import unittest
from unittest.mock import patch

from evolis.dashboard import RemotePreviewServer
from evolis.session_binding import Caller, SessionBinding
from evolis.workflow import CapabilityRegistry


ORIGIN = 'https://fixture.example.ts.net:8443'
PREFIX = '/evolis/fixture'
LOGIN = 'reviewer@example.test'
REQUIRED = {
    'Host': 'localhost',
    'X-Forwarded-Host': 'fixture.example.ts.net:8443',
    'X-Forwarded-Proto': 'https',
    'Tailscale-User-Login': LOGIN,
}


class UnixConnection(HTTPConnection):
    def __init__(self, socket_path):
        super().__init__('localhost', timeout=3)
        self.socket_path = socket_path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.socket_path)


@unittest.skipUnless(os.name == 'posix' and hasattr(socket, 'AF_UNIX'), 'requires private Unix sockets')
class RemotePreviewTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        (self.root / 'workflow').mkdir()
        (self.root / 'task').mkdir()
        (self.root / 'profiles' / 'alternate').mkdir(parents=True)
        (self.root / 'profiles' / 'alternate' / 'config.yaml').write_text('{}\n')
        (self.root / 'workflow' / 'demo.yaml').write_text(
            'schema: evolis.workflow/v1\nid: demo\ntasks: [{id: A, uses: card, rely: []}]\n')
        (self.root / 'task' / 'card.yaml').write_text(
            'title: Inspect fixture\nguide: Read only\ntools: []\nacceptance: []\n')
        self.run_id = SessionBinding(self.root).run(Caller('fixture', 'route'), {'workflow_name': 'demo'},
                                                   CapabilityRegistry({}, {}))['run_id']
        self.options = dict(public_origin=ORIGIN, identity=LOGIN, path_prefix=PREFIX)
        self.server = RemotePreviewServer(data_root=self.root, **self.options)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': .01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def request(self, path='/', *, method='GET', headers=None, extra=()):
        connection = UnixConnection(self.server.socket_path)
        try:
            connection.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            for key, value in (*((REQUIRED if headers is None else headers).items()), *extra):
                connection.putheader(key, value)
            connection.endheaders()
            response = connection.getresponse()
            return response.status, response.headers, response.read().decode('utf-8')
        finally:
            connection.close()

    def test_socket_is_private_and_removed_on_close(self):
        with RemotePreviewServer(data_root=self.root, **self.options) as server:
            location = Path(server.socket_path)
            self.assertTrue(location.is_absolute())
            self.assertEqual(server.socket.family, socket.AF_UNIX)
            self.assertTrue(location.is_socket())
            self.assertEqual(stat.S_IMODE(location.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(location.parent.stat().st_mode), 0o700)
            self.assertEqual(server.url, ORIGIN + PREFIX + '/')
        self.assertFalse(location.parent.exists())

    def test_invalid_configuration_fails_before_binding(self):
        for field, value in (
            ('public_origin', 'http://fixture.example.ts.net'), ('public_origin', ORIGIN + '/'),
            ('public_origin', 'https://fixture.example.ts.net:65536'),
            ('identity', ''), ('identity', 'two,users'), ('identity', ' leading'),
            ('path_prefix', '/'), ('path_prefix', '/preview/'), ('path_prefix', '/preview/../secret'),
            ('path_prefix', '/preview%2fsecret'),
        ):
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                RemotePreviewServer(data_root=self.root, **(self.options | {field: value}))

    def test_exact_authority_scheme_and_identity_before_render(self):
        with patch.object(self.server.run_views, 'render', wraps=self.server.run_views.render) as render:
            for key, value in REQUIRED.items():
                missing = {k: v for k, v in REQUIRED.items() if k != key}
                for headers, extra in (
                    (missing, ()), (REQUIRED | {key: value + '.other'}, ()),
                    (REQUIRED | {key: value + ',' + value}, ()), (REQUIRED, ((key.lower(), value),)),
                ):
                    with self.subTest(header=key, headers=headers, extra=extra):
                        self.assertEqual(self.request(headers=headers, extra=extra)[0], 403)
            self.assertEqual(self.request(headers=REQUIRED | {'X-Forwarded-Host': 'fixture.example.ts.net'})[0], 403)
            self.assertEqual(self.request(extra=(('Tailscale-Funnel-Request', 'true'),))[0], 403)
            render.assert_not_called()

    def test_origin_and_fetch_site(self):
        navigation = (('Sec-Fetch-Site', 'same-site'), ('Sec-Fetch-Mode', 'navigate'),
                      ('Sec-Fetch-Dest', 'document'), ('Sec-Fetch-User', '?1'))
        self.assertEqual(self.request(extra=navigation)[0], 200)
        self.assertEqual(self.request(extra=navigation[:-1])[0], 200)
        cross_site = (('Sec-Fetch-Site', 'cross-site'), *navigation[1:-1])
        self.assertEqual(self.request(extra=cross_site)[0], 200)
        self.assertEqual(self.request(extra=cross_site + (('Cookie', 'qa=fixture'),))[0], 200)
        for denied in (
            (cross_site[0], cross_site[1], ('Sec-Fetch-Dest', 'iframe')),
            (cross_site[0], ('Sec-Fetch-Mode', 'cors'), ('Sec-Fetch-Dest', 'empty')),
            cross_site + (('Sec-Fetch-Dest', 'document'),),
            cross_site + (('Origin', 'https://other.example.ts.net'),),
        ):
            self.assertEqual(self.request(extra=denied)[0], 403)
        self.assertEqual(self.request(method='POST', extra=navigation)[0], 403)
        self.assertEqual(self.request(extra=navigation + (('Origin', 'https://other.example.ts.net'),))[0], 403)
        self.assertEqual(self.request(headers=REQUIRED | {'Tailscale-User-Login': 'other@example.test'},
                                      extra=navigation)[0], 403)
        self.assertEqual(self.request()[0], 200)
        self.assertEqual(self.request(extra=(('Origin', ORIGIN), ('Sec-Fetch-Site', 'same-origin')))[0], 200)
        self.assertEqual(self.request(extra=(('Sec-Fetch-Site', 'none'),))[0], 200)
        for extra in (
            (('Origin', ORIGIN + '/'),), (('Origin', 'null'),), (('Origin', 'https://fixture.example.ts.net'),),
            (('Origin', ORIGIN), ('origin', ORIGIN)), (('Origin', ORIGIN + ', ' + ORIGIN),),
            (('Sec-Fetch-Site', 'same-site'),), (('Sec-Fetch-Site', 'cross-site'),),
            (('Sec-Fetch-Site', 'same-origin'), ('Sec-Fetch-Site', 'same-origin')),
        ):
            with self.subTest(extra=extra):
                self.assertEqual(self.request(extra=extra)[0], 403)

    def test_read_route_allowlist_and_methods(self):
        run = f'/p/default/runs/{self.run_id}'
        with patch.object(self.server.run_views, 'render') as render:
            for path in (
                '/events', '/requests', '/updates?check=1', '/updates/install', '/integrations', '/trajectory',
                '/p/default/requests', '/p/default/updates?check=1', '/p/default/integrations',
                '/p/default/trajectory', run + '/tasks/A/evidence/report', run + '/tasks/A/recorded-evidence/report',
                '/other', PREFIX + '/runs', '//runs', ORIGIN + '/runs', '/runs/../updates',
                '/p/default/%72uns', run + '/tasks/%2E%2E', run + '/tasks/A%2FB', '/runs#fragment',
            ):
                with self.subTest(path=path):
                    self.assertEqual(self.request(path)[0], 404)
            for method in ('POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS', 'TRACE', 'CONNECT'):
                status, headers, _ = self.request('/runs', method=method, extra=(('Content-Length', '3'),))
                self.assertEqual(status, 405)
                self.assertEqual(headers['Allow'], 'GET, HEAD')
            self.assertEqual(self.request(extra=(('Content-Length', '3'),))[0], 400)
            self.assertEqual(self.request(extra=(('Transfer-Encoding', 'chunked'),))[0], 400)
            render.assert_not_called()

    def test_mount_keeps_profile_run_task_and_filter_navigation_inside_preview(self):
        before = {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        run = f'/p/default/runs/{self.run_id}'
        task = run + '/tasks/A'
        for path, expected in (
            ('/', (run, '/p/alternate/platform-preview', '/p/default/platform-preview/workflows')),
            ('/p/default/runs?q=demo', (run + '?q=demo', '/p/default/runs')),
            (run, (task, run + '#timeline')),
            (task, (run, task + '#timeline')),
            ('/p/default/platform-preview/workflows/demo', ('/p/default/platform-preview/workflows/tasks/card',)),
        ):
            with self.subTest(path=path):
                status, headers, page = self.request(path)
                self.assertEqual(status, 200)
                self.assertEqual(headers['Cache-Control'], 'no-store')
                self.assertEqual(headers['Referrer-Policy'], 'no-referrer')
                for target in expected:
                    self.assertIn('="' + PREFIX + target + '"', page)
                self.assertNotIn('href="/p/', page)
                self.assertNotIn('action="/p/', page)
                self.assertIn('aria-disabled="true"', page)
                self.assertNotRegex(page, r'href="[^\"]*/(?:requests|updates|integrations|trajectory)(?:[?\"])')
        status, headers, body = self.request(task)
        self.assertIn('Task timeline', body)
        head_status, head_headers, head_body = self.request(task, method='HEAD')
        self.assertEqual((head_status, head_body), (status, ''))
        self.assertEqual(int(head_headers['Content-Length']), len(body.encode()))
        self.assertEqual(head_headers['Content-Length'], headers['Content-Length'])
        self.assertEqual({p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}, before)
