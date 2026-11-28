"""Local, in-memory HTTP viewer for Hook metadata and synthetic test events."""

from collections import deque
from dataclasses import dataclass
from html import escape
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
import re
from threading import Lock, Thread
from time import monotonic
from typing import cast


HOST = "127.0.0.1"
DEFAULT_PORT = 8765
MAX_BODY_BYTES = 64 * 1024
MAX_EVENTS = 100


@dataclass(frozen=True)
class Event:
    method: str
    path: str
    query: str
    body: str


def _text(value: str) -> str:
    # A numeric reference preserves CR through HTML's newline normalization.
    return escape(value).replace("\r", "&#13;")


def _render(events: deque[Event], *, show_runs: bool = False) -> bytes:
    rows = []
    for event in events:
        rows.append(
            '<li><dl>'
            f'<dt>Method</dt><dd>{_text(event.method)}</dd>'
            f'<dt>Path</dt><dd>{_text(event.path)}</dd>'
            f'<dt>Query</dt><dd>{_text(event.query)}</dd>'
            f'<dt>Body</dt><dd>{_text(event.body)}</dd>'
            '</dl></li>'
        )
    return (
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<title>Evolis Dummy Dashboard</title>'
        '<style>body{font:1rem system-ui;margin:2rem auto;padding:0 1rem;max-width:60rem}'
        'nav a{display:inline-block;padding:.55rem 0}'
        'dt{font-weight:bold}dd{margin:0 0 .75rem;font-family:monospace;'
        'white-space:pre-wrap;overflow-wrap:anywhere}li{border-top:1px solid #aaa;padding-top:1rem}</style>'
        + ('<nav aria-label="Dashboard"><a href="/runs">Runs</a></nav>' if show_runs else '') +
        '<h1>Evolis Dummy Dashboard</h1>'
        '<p>Local debug viewer for Hook metadata and synthetic data. '
        'Event receipt does not indicate tool or task success. Never send secrets or sensitive tool results.</p>'
        f'<h2>Events ({len(events)})</h2><ol>{"".join(rows)}</ol></html>'
    ).encode('utf-8')


class DashboardServer(HTTPServer):
    def __init__(self, port: int, profile_root=None, *, platform_preview=False, preview_roots=(),
                 data_root=None, initial_profile='default'):
        self.run_views = None
        if data_root is not None:
            from .dashboard_runs import ProfileViews
            self.run_views = ProfileViews(data_root, initial_profile)
        elif profile_root is not None:
            from .dashboard_runs import RunViews
            self.run_views = RunViews(profile_root, platform_preview=platform_preview, preview_roots=preview_roots)
        self.events: deque[Event] = deque(maxlen=MAX_EVENTS)
        from .updates import package_version
        self.running_version = package_version()
        self.update_check = ReleaseCheck()
        # Serial handling keeps accepted events in receive order without shared locks.
        super().__init__((HOST, port), DashboardHandler)
        self.authority = f"{HOST}:{self.server_port}"
        self.url = f"http://{self.authority}"


class ReleaseCheck:
    """Single-flight, bounded read-only Git check; never hold up the local listener."""

    def __init__(self):
        self.lock = Lock()
        self.pending = False
        self.result = None
        self.retry_after = 0.0

    def view(self, *, check=False):
        with self.lock:
            if check and not self.pending and monotonic() >= self.retry_after:
                self.pending = True
                Thread(target=self._query, daemon=True).start()
            return self.pending, self.result

    def _query(self):
        from .updates import UpdateError, check_releases
        try:
            result = check_releases()
        except UpdateError:
            result = '无法读取发布版本；请检查 GitHub 网络和私有仓库读取权限。'
        with self.lock:
            self.result = result
            self.retry_after = monotonic() + 20
            self.pending = False


class DashboardHandler(BaseHTTPRequestHandler):
    timeout = 5

    @property
    def dashboard(self) -> DashboardServer:
        return cast(DashboardServer, self.server)

    def log_message(self, format, *args):
        # Request URLs can contain private data; never print them to the console.
        pass

    def _reply(self, status: HTTPStatus, body: bytes = b"", *, html: bool = False, refresh: bool = False):
        self.send_response(status)
        self.send_header("Content-Type", ("text/html" if html else "text/plain") + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'")
        if refresh:
            self.send_header('Refresh', '1; url=/updates')
        self.end_headers()
        self.wfile.write(body)

    def _local_request(self) -> bool:
        if self.headers.get_all("Host") != [self.dashboard.authority]:
            self._reply(HTTPStatus.FORBIDDEN, b"Use the printed dashboard URL.\n")
            return False
        return True

    def do_GET(self):
        if not self._local_request():
            return
        path, _, query = self.path.partition("?")
        if path == '/favicon.ico':
            self._reply(HTTPStatus.NO_CONTENT)
            return
        views = self.dashboard.run_views
        if path == '/requests' or (path == '/' and views is None):
            self._reply(HTTPStatus.OK, _render(self.dashboard.events, show_runs=views is not None), html=True)
            return
        if views is None:
            self._reply(HTTPStatus.NOT_FOUND)
            return
        from .dashboard_runs import page
        from .query import QueryNotFound
        if path == '/updates':
            if self.headers.get('Sec-Fetch-Site') in {'cross-site', 'same-site'}:
                self._reply(HTTPStatus.FORBIDDEN)
                return
            pending, result = self.dashboard.update_check.view(check=query == 'check=1')
            body = f'<p>当前运行版本：<code>{escape(self.dashboard.running_version)}</code></p>'
            body += ('<form method="get" action="/updates"><button name="check" value="1">'
                     '检查最新版本</button></form>')
            if pending:
                body += '<p role="status">正在检查…</p>'
            elif isinstance(result, dict):
                for channel, label in (('stable', '稳定'), ('preview', '预览')):
                    release = result.get(channel)
                    if release is not None:
                        body += (f'<p>最新{label}：<code>{escape(release.tag)}</code> · '
                                 f'<code>evolis update --channel {channel}</code></p>')
                    else:
                        body += f'<p>暂无已发布的{label}版。</p>'
            elif isinstance(result, str):
                body += f'<p role="status">{escape(result)}</p>'
            body += '<p>网页只检查版本。更新 CLI 不会安装或改动任何 Hermes Profile。</p>'
            self._reply(HTTPStatus.OK, page('版本更新', body), html=True, refresh=pending)
            return
        try:
            body = views.render(path, query)
        except QueryNotFound:
            self._reply(HTTPStatus.NOT_FOUND, page('Not found', '<p>No matching committed record.</p>'), html=True)
        except (OSError, ValueError, KeyError, TypeError):
            self._reply(HTTPStatus.INTERNAL_SERVER_ERROR,
                        page('Could not read records', '<p>Check the selected Profile locally.</p>'), html=True)
        else:
            self._reply(HTTPStatus.OK, body, html=True)

    def do_POST(self):
        lengths = self.headers.get_all("Content-Length", [])
        if "Transfer-Encoding" in self.headers or len(lengths) != 1 or not re.fullmatch(r"[0-9]+", lengths[0]):
            self._reply(HTTPStatus.BAD_REQUEST, b"A single Content-Length is required.\n")
            return
        digits = lengths[0].lstrip("0") or "0"
        if len(digits) > len(str(MAX_BODY_BYTES)) or int(digits) > MAX_BODY_BYTES:
            self._reply(HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
            return
        size = int(digits)
        try:
            data = self.rfile.read(size)
            if len(data) != size:
                self._reply(HTTPStatus.BAD_REQUEST, b"Incomplete request body.\n")
                return
        except TimeoutError:
            self._reply(HTTPStatus.REQUEST_TIMEOUT)
            return
        # Consume a bounded body before rejecting its metadata, so closing the
        # connection with unread bytes does not abort the response on Windows.
        if not self._local_request():
            return
        path, _, query = self.path.partition("?")
        if path != "/events":
            self._reply(HTTPStatus.NOT_FOUND)
            return
        origins = self.headers.get_all("Origin", [])
        if (origins and origins != [self.dashboard.url]) or self.headers.get("Sec-Fetch-Site") in {"cross-site", "same-site"}:
            self._reply(HTTPStatus.FORBIDDEN, b"Cross-origin submissions are not allowed.\n")
            return
        if any(key in self.headers for key in ("Authorization", "Proxy-Authorization", "Cookie")):
            self._reply(HTTPStatus.BAD_REQUEST, b"Do not send credential headers.\n")
            return
        try:
            body = data.decode("utf-8")
        except UnicodeDecodeError:
            self._reply(HTTPStatus.BAD_REQUEST, b"Send UTF-8 text or JSON.\n")
            return
        if "\0" in body:
            self._reply(HTTPStatus.BAD_REQUEST, b"NUL bytes are not supported.\n")
            return
        self.dashboard.events.append(Event(self.command, path, query, body))
        self._reply(HTTPStatus.CREATED, b"Event recorded.\n")


def serve(port: int, profile_root=None, *, platform_preview=False, preview_roots=(),
          data_root=None, initial_profile='default') -> None:
    with DashboardServer(port, profile_root, platform_preview=platform_preview, preview_roots=preview_roots,
                         data_root=data_root, initial_profile=initial_profile) as server:
        print(f"{server.url}/", flush=True)
        server.serve_forever()
