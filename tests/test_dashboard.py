import http.client
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from urllib.parse import urlsplit

from evolis.dashboard import DashboardServer, HOST, MAX_BODY_BYTES


class DashboardTests(unittest.TestCase):
    def setUp(self):
        server = DashboardServer(0)
        self.server = server
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection(HOST, self.server.server_port, timeout=5)
        try:
            connection.request(method, path, body, headers or {})
            response = connection.getresponse()
            return response.status, response.read().decode("utf-8")
        finally:
            connection.close()

    def test_post_text_and_json_then_refresh(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        self.assertIn("Events (0)", self.request("GET", "/")[1])
        self.assertEqual(self.request("POST", "/events?q=%3C&x=+", b'\n<M & "text">\r\n', {"Content-Type": "text/plain"}),
                         (201, "Event recorded.\n"))
        self.assertEqual(self.request("POST", "/events?q=json", '{ "name": "演示" }'.encode(), {"Content-Type": "application/json"})[0], 201)
        status, html = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("Events (2)", html)
        self.assertIn("<dd>POST</dd><dt>Path</dt><dd>/events</dd>", html)
        self.assertIn("<dd>q=%3C&amp;x=+</dd>", html)
        self.assertLess(html.index("\n&lt;M &amp; &quot;text&quot;&gt;&#13;\n"), html.index('{ &quot;name&quot;: &quot;演示&quot; }'))
        self.assertEqual(self.request("GET", "/"), (status, html))
        self.assertEqual(self.request("GET", "/events")[0], 404)
        self.assertEqual(self.request("POST", "/", b"not an event")[0], 404)

    def test_rejected_posts_do_not_enter_event_list(self):
        for headers, status in [({"Origin": "https://example.test"}, 403),
                                ({"Host": "example.test"}, 403),
                                ({"Authorization": "synthetic"}, 400),
                                ({"Cookie": "synthetic=1"}, 400),
                                ({"Content-Length": "invalid"}, 400),
                                ({"Transfer-Encoding": "chunked"}, 400)]:
            with self.subTest(headers=headers):
                body = None if {"Content-Length", "Transfer-Encoding"}.intersection(headers) else b"synthetic"
                self.assertEqual(self.request("POST", "/events", body, headers)[0], status)
        self.assertEqual(self.request("POST", "/events", b"\xff")[0], 400)
        self.assertEqual(self.request("POST", "/events", b"\0")[0], 400)
        self.assertEqual(self.request("POST", "/events", None,
                                      {"Content-Length": str(MAX_BODY_BYTES + 1)})[0], 413)
        self.assertIn("Events (0)", self.request("GET", "/")[1])


class DashboardCLITests(unittest.TestCase):
    def test_starts_without_hermes_or_env_file(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, ".env").write_bytes(b"\xff")
            env = dict(os.environ, HERMES_PYTHON="missing-hermes-python")
            env.pop("PYTHONPATH", None)
            launcher = Path(__file__).resolve().parents[1] / "evolis.py"
            with subprocess.Popen([sys.executable, str(launcher), "dashboard", "--hooks-only", "--port", "0"],
                                  cwd=directory, env=env, stdout=subprocess.PIPE, text=True) as process:
                try:
                    line = []
                    stream = process.stdout
                    assert stream is not None
                    reader = threading.Thread(target=lambda: line.append(stream.readline()))
                    reader.start()
                    reader.join(10)
                    self.assertFalse(reader.is_alive(), "dashboard did not print a URL")
                    url = urlsplit(line[0].strip())
                    self.assertEqual((url.scheme, url.hostname, url.path), ("http", "127.0.0.1", "/"))
                    connection = http.client.HTTPConnection(url.hostname, url.port, timeout=5)
                    try:
                        connection.request("GET", "/")
                        response = connection.getresponse()
                        self.assertEqual(response.status, 200)
                        self.assertIn(b"Evolis Dummy Dashboard", response.read())
                    finally:
                        connection.close()
                finally:
                    process.terminate()
                    process.wait(timeout=5)
