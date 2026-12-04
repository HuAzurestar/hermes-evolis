"""Local, in-memory HTTP viewer for Hook metadata and synthetic test events."""

from collections import deque
from dataclasses import dataclass
from hmac import compare_digest
from html import escape
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
import os
from pathlib import Path
import re
import socket
from socketserver import TCPServer
import sqlite3
from secrets import token_urlsafe
from tempfile import TemporaryDirectory
from threading import Thread

from typing import cast
from urllib.parse import parse_qs, unquote

from . import dashboard_react


HOST = "127.0.0.1"
DEFAULT_PORT = 8765
MAX_BODY_BYTES = 64 * 1024
MAX_EVENTS = 100
INTEGRATIONS = '/integrations'
PROJECTS_PATH = '/projects'
PROFILE_SUMMARY_PATHS = {'/', '/runs', '/platform-preview', '/platform-preview/profiles'}


def _settings_path(path):
    match = re.fullmatch(r'(?:/p/[^/]+)?(/integrations|/projects)', path)
    return match[1] if match else None


@dataclass(frozen=True)
class Event:
    method: str
    path: str
    query: str
    body: str


def _text(value: str) -> str:
    # A numeric reference preserves CR through HTML's newline normalization.
    return escape(value).replace("\r", "&#13;")


def _hook_body(events: deque[Event]) -> str:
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
    return ('<p>Local debug viewer for Hook metadata and synthetic data. '
            'Event receipt does not indicate tool or task success. Never send secrets or sensitive tool results.</p>'
            f'<h2>Events ({len(events)})</h2><ol class="step-list">{"".join(rows)}</ol>')


def _render(events: deque[Event], *, show_runs: bool = False) -> bytes:
    return (
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<title>Evolis Dummy Dashboard</title>'
        '<style>body{font:1rem system-ui;margin:2rem auto;padding:0 1rem;max-width:60rem}'
        'nav a{display:inline-block;padding:.55rem 0}'
        'dt{font-weight:bold}dd{margin:0 0 .75rem;font-family:monospace;'
        'white-space:pre-wrap;overflow-wrap:anywhere}li{border-top:1px solid #aaa;padding-top:1rem}</style>'
        + ('<nav aria-label="Dashboard"><a href="/runs">Runs</a></nav>' if show_runs else '') +
        '<h1>Evolis Dummy Dashboard</h1>' + _hook_body(events) + '</html>'
    ).encode('utf-8')


class DashboardServer(HTTPServer):
    def __init__(self, port: int, profile_root=None, *, platform_preview=False, preview_roots=(),
                 data_root=None, initial_profile='default', running_version=None, pricing=None):
        self.run_views = None
        if data_root is not None:
            from .dashboard_runs import ProfileViews
            self.run_views = ProfileViews(data_root, initial_profile)
        elif profile_root is not None:
            from .dashboard_runs import RunViews
            self.run_views = RunViews(profile_root, platform_preview=platform_preview, preview_roots=preview_roots)
        self.events: deque[Event] = deque(maxlen=MAX_EVENTS)
        self.integration_token = token_urlsafe(32)
        self.asset_token = token_urlsafe(32)
        self.run_action_token = token_urlsafe(32)
        self.feedback_token = token_urlsafe(32)
        self.pricing = pricing
        public_origin = os.environ.get('EVOLIS_DASHBOARD_ACTION_ORIGIN', '')
        proxy_token = os.environ.get('EVOLIS_DASHBOARD_OPERATOR_PROXY_TOKEN', '')
        if bool(public_origin) != bool(proxy_token) or (proxy_token and not re.fullmatch(r'[\w-]{32,}', proxy_token, re.ASCII)):
            raise ValueError('Dashboard actions require both an HTTPS origin and a private operator proxy token.')
        from .dashboard_interaction import secure_origin
        if public_origin and not secure_origin(public_origin):
            raise ValueError('Dashboard action origin must be HTTPS or literal loopback HTTP without a path.')
        self.public_action_origin = public_origin
        self.operator_proxy_token = proxy_token
        self.operator_base_path = os.environ.get('EVOLIS_DASHBOARD_OPERATOR_BASE_PATH', '')
        if (not re.fullmatch(r'(?:/[A-Za-z0-9_-]+)*', self.operator_base_path)
                or self.operator_base_path and not proxy_token):
            raise ValueError('An operator base path requires an authenticated proxy and a canonical mount path.')
        from ...adapters.hermes.updates import package_version
        from .dashboard_updates import ReleaseCheck
        self.running_version = package_version() if running_version is None else running_version
        self.update_check = ReleaseCheck(self.running_version, self.shutdown)
        # Serial handling keeps accepted events in receive order without shared locks.
        super().__init__((HOST, port), DashboardHandler)
        self.authority = f"{HOST}:{self.server_port}"
        self.url = f"http://{self.authority}"


_DNS_LABEL = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
_HTTPS_ORIGIN = re.compile(rf'https://({_DNS_LABEL}(?:\.{_DNS_LABEL})*)(?::([1-9][0-9]{{0,4}}))?')
_PROFILE_SCOPE = r'/p/[a-z0-9][a-z0-9_-]{0,63}'
_SEGMENT = r'(?:[A-Za-z0-9._~-]|%[0-9A-Fa-f]{2})+'
_PREVIEW_ROUTE = re.compile(
    rf'(?:{_PROFILE_SCOPE})?(?:/runs(?:/[0-9a-f]{{32}}(?:/tasks/{_SEGMENT})?)?'
    rf'|/platform-preview(?:/profiles|/workflows(?:/tasks)?(?:/{_SEGMENT})?)?)'
)


def _remote_read_route(path):
    if path == '/':
        return True
    if not _PREVIEW_ROUTE.fullmatch(path):
        return False
    # Decode segments only to validate them; routing still uses the raw target.
    try:
        parts = (unquote(part, errors='strict') for part in path[1:].split('/'))
        return all(part not in ('.', '..') and not re.search(r'[/\\%\x00-\x1f\x7f]', part)
                   for part in parts)
    except UnicodeDecodeError:
        return False


class RemotePreviewServer(TCPServer):
    """Read-only QA backend for Tailscale Serve or direct tailnet HTTPS.

    The caller supplies an isolated fixture data root, and must mount this
    socket only at ``path_prefix`` via Serve's ``--set-path``. Serve strips the
    mount before forwarding and authenticates the login header. The socket
    trusts the current Unix account (and privileged local processes), not
    other local users. Direct HTTPS uses the accepted peer socket for identity,
    not HTTP headers. No remote headers select the fixture root or mount.
    """

    def __init__(self, *, data_root, initial_profile='default', public_origin, identity, path_prefix, direct=None):
        origin = _HTTPS_ORIGIN.fullmatch(public_origin)
        if (not origin or len(origin[1]) > 253
                or (origin[2] and (int(origin[2]) > 65535 or origin[2] == '443'))):
            raise ValueError('Remote preview requires an exact HTTPS origin (no path or default port)')
        identities = (identity,) if isinstance(identity, str) else tuple(identity)
        if not identities or any(not re.fullmatch(r'[\x21-\x2b\x2d-\x7e]+', login) for login in identities):
            raise ValueError('Remote preview requires exact Tailscale logins')
        if not re.fullmatch(r'(?:/[A-Za-z0-9_-]+)*', path_prefix):
            raise ValueError('Remote preview requires a canonical path prefix')
        if direct is None and (os.name != 'posix' or not hasattr(socket, 'AF_UNIX')):
            raise OSError('Remote preview requires private Unix-domain sockets')

        from .dashboard_runs import ProfileViews
        self.run_views = ProfileViews(data_root, initial_profile)
        self.authority = public_origin.removeprefix('https://')
        self.public_origin = public_origin
        self.identities = frozenset(identities)
        self.path_prefix = path_prefix
        self.url = public_origin + path_prefix + '/'
        self.direct = direct
        self._socket_dir = None
        if direct is not None:
            super().__init__((direct[0], int(origin[2] or '443')), RemotePreviewHandler)
            return
        self.address_family = socket.AF_UNIX
        self._socket_dir = TemporaryDirectory(prefix='ev-')
        self.socket_path = str(Path(self._socket_dir.name).absolute() / 'http.sock')
        try:
            # TCPServer is also the stdlib implementation behind UnixStreamServer.
            super().__init__(self.socket_path, RemotePreviewHandler, bind_and_activate=False)  # type: ignore[arg-type]
            self.server_bind()
            # The enclosing 0700 directory already protects the bind/chmod window.
            os.chmod(self.socket_path, 0o600)
            self.server_activate()
        except BaseException:
            if hasattr(self, 'socket'):
                self.server_close()
            else:
                self._socket_dir.cleanup()
            raise

    def server_close(self):
        try:
            super().server_close()
        finally:
            if self._socket_dir is not None:
                self._socket_dir.cleanup()

    def get_request(self):
        connection, address = super().get_request()
        if self.direct is not None:
            connection.settimeout(5)
            try:
                connection = self.direct[1].wrap_socket(connection, server_side=True)
            except OSError:
                connection.close()
                raise
        return connection, address


_RSI_ROUTE = r'/runs/([0-9a-f]{32})(?:/tasks/([^/]+))?/rsi/(feedback|benchmark)'
_RSI_ENDPOINT = re.compile(r'(?:/p/[^/]+)?' + _RSI_ROUTE)


class DashboardHandler(BaseHTTPRequestHandler):
    timeout = 5

    @property
    def dashboard(self) -> DashboardServer:
        return cast(DashboardServer, self.server)

    def log_message(self, format, *args):
        # Request URLs can contain private data; never print them to the console.
        pass

    def _reply(self, status: HTTPStatus, body: bytes = b"", *, html: bool = False, refresh: str | None = None,
               location: str | None = None, filename: str | None = None,
               content_type: str | None = None, cache_control: str = 'no-store', csp: str | None = None):
        prefix = self.dashboard.operator_base_path if html and self._operator_request() else ''
        if prefix:
            body = _mount_operator(body, prefix.encode('ascii'))
            if refresh and refresh.startswith('/') and not refresh.startswith('//'):
                refresh = prefix + refresh
        self.send_response(status)
        self.send_header("Content-Type", content_type or
                         ("application/json" if filename else "text/html" if html else "text/plain") + "; charset=utf-8")
        if filename:
            self.send_header('Content-Disposition', f'attachment; filename="{filename}"')
        if location:
            self.send_header('Location', location)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", csp or
                         "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; form-action 'self'")
        if refresh:
            self.send_header('Refresh', '1; url=' + refresh)
        self.end_headers()
        self.wfile.write(body)

    def _local_request(self) -> bool:
        if self.headers.get_all("Host") != [self.dashboard.authority]:
            self._reply(HTTPStatus.FORBIDDEN, b"Use the printed dashboard URL.\n")
            return False
        return True

    def _operator_request(self) -> bool:
        expected = self.dashboard.operator_proxy_token
        tokens = self.headers.get_all('X-Evolis-Operator-Proxy', [])
        return bool(expected and len(tokens) == 1 and tokens[0].isascii() and compare_digest(tokens[0], expected))

    def _updates_page(self, scoped=None):
        from .dashboard_assets import update_summary
        from .dashboard_runs import RunViews, page
        target = scoped.scope + '/updates' if scoped is not None else '/updates'
        body, pending, finished = self.dashboard.update_check.render(check_path=target)
        views = scoped or self.dashboard.run_views
        if isinstance(views, RunViews) and views.integrations_enabled:
            body += update_summary(views, self.dashboard.running_version, writable=not finished)
        rendered = (scoped._page('版本更新', body, switch_to='/updates') if scoped is not None else page('版本更新', body))
        self._reply(HTTPStatus.OK, rendered, html=True, refresh=target if pending else None)
        if finished:
            self.dashboard.update_check.close_if_queued()

    def _asset_request(self, path, query, data=None):
        from .dashboard_assets import request
        from .dashboard_runs import ProfileViews
        from ...core.query import QueryNotFound

        views = self.dashboard.run_views
        try:
            if isinstance(views, ProfileViews):
                if not path.startswith('/p/'):
                    raise QueryNotFound('Explicit Profile required')
                views, path = views.resolve(path)
            if views is None or not views.integrations_enabled:
                raise QueryNotFound('Page not found')
            operator = self._operator_request()
            origin = self.dashboard.public_action_origin if operator else self.dashboard.url
            status, body, location = request(views, path, token=self.dashboard.asset_token,
                                             version=self.dashboard.running_version, headers=self.headers,
                                             origin=origin, query=query, data=data)
            if location and operator:
                location = self.dashboard.operator_base_path + location
            self._reply(status, body, html=bool(body), location=location)
        except QueryNotFound:
            self._reply(HTTPStatus.NOT_FOUND)
        except (OSError, ValueError):
            self._reply(HTTPStatus.INTERNAL_SERVER_ERROR)

    def _profile_summary(self, views, path, body):
        from .dashboard_runs import ProfileViews
        from ...adapters.hermes.lifecycle import profile_drift

        if isinstance(views, ProfileViews):
            scoped, _ = views.resolve(path)
            home = scoped.queries.root
        elif path.startswith('/p/'):
            name = path[3:].partition('/')[0]
            home = views.preview_profiles.get(name)
        else:
            home = views.queries.root
        if home is None:
            return body
        lines = profile_drift(home, home.name, self.dashboard.running_version)
        if not lines:
            return body
        # Both static summary templates start their <main> content with a single h1.
        heading, separator, content = body.partition(b'</h1>')
        if not separator:
            return body
        banner = (f'<section role="alert"><p><strong>{escape(lines[0])}</strong></p>'
                  + ''.join(f'<p><code>{escape(command)}</code></p>' for command in lines[1:-1])
                  + f'<p>{escape(lines[-1])}</p></section>')
        return heading + separator + banner.encode('utf-8') + content

    def _profile_settings(self, path, section, query, data=None):
        from .dashboard_runs import ProfileViews, page
        from ...core.query import QueryNotFound

        views = self.dashboard.run_views
        try:
            if isinstance(views, ProfileViews):
                if data is not None and path == section:
                    raise QueryNotFound('Use an explicit Profile for settings changes')
                views, path = views.resolve(path)
            if views is None or path != section or not views.integrations_enabled:
                raise QueryNotFound('Page not found')
        except QueryNotFound:
            self._reply(HTTPStatus.NOT_FOUND)
            return
        except (OSError, ValueError):
            self._reply(HTTPStatus.INTERNAL_SERVER_ERROR,
                        page('Profile 设置不可用', '<p>请在本机检查此 Profile。</p>'), html=True)
            return

        if section == PROJECTS_PATH:
            from .dashboard_projects import project_request as request
        else:
            from .dashboard_multica import integration_request as request
        status, body = request(views, token=self.dashboard.integration_token, headers=self.headers,
                               origin=self.dashboard.url, query=query, data=data)
        self._reply(status, body, html=bool(body))

    def _rsi(self, path, query, data=None):
        from urllib.parse import unquote, urlencode
        from .dashboard_rsi import (BENCHMARK_FILENAME, MAX_FORM_BYTES, AnnotationError, FeedbackForbidden,
                                   benchmark_bytes, render_bad_case_preview, submit_feedback)
        from .dashboard_runs import ProfileViews, run_path, task_path
        from ...core.query import QueryNotFound

        try:
            views = self.dashboard.run_views
            if isinstance(views, ProfileViews):
                if not path.startswith('/p/'):
                    raise QueryNotFound('Explicit Profile required')
                views, path = views.resolve(path)
            match = re.fullmatch(_RSI_ROUTE, path)
            if views is None or not views.integrations_enabled or not match:
                raise QueryNotFound('Page not found')
            run_id, task, action = match.groups()
            task = unquote(task, errors='strict') if task else None
            target = views.scope + (task_path(run_id, task) if task else run_path(run_id))
            if data is not None and action == 'feedback':
                if (self.headers.get_all('Origin') != [self.dashboard.url]
                        or self.headers.get_all('Sec-Fetch-Site', []) not in ([], ['same-origin'])):
                    raise FeedbackForbidden('Same origin required')
                if query or len(data) > MAX_FORM_BYTES or len(self.headers.get_all('Content-Type', [])) != 1:
                    raise AnnotationError('Invalid feedback form')
                if self.headers.get_content_type() != 'application/x-www-form-urlencoded':
                    self._reply(HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
                    return
                submit_feedback(views.queries.root, run_id, data, token=self.dashboard.feedback_token, task=task)
                self._reply(HTTPStatus.SEE_OTHER, location=target + '#rsi-feedback')
            elif data is None and action == 'benchmark':
                params = parse_qs(query, max_num_fields=2, keep_blank_values=True, strict_parsing=True) if query else {}
                if set(params) - {'selection', 'download'} or any(len(values) != 1 for values in params.values()):
                    raise AnnotationError('Invalid benchmark query')
                choice = params.get('selection', ['failed'])[0]
                result = benchmark_bytes(views.queries.root, run_id, selection=choice, task=task)
                if params.get('download') == ['1']:
                    self._reply(HTTPStatus.OK, result, filename=BENCHMARK_FILENAME)
                else:
                    download = target + '/rsi/benchmark?' + urlencode({'selection': choice, 'download': '1'})
                    body = render_bad_case_preview(result, download_path=download)
                    self._reply(HTTPStatus.OK, views._page('RSI Benchmark', body, selected=run_id), html=True)
            else:
                self._reply(HTTPStatus.METHOD_NOT_ALLOWED)
        except FeedbackForbidden:
            self._reply(HTTPStatus.FORBIDDEN)
        except QueryNotFound:
            self._reply(HTTPStatus.NOT_FOUND)
        except ValueError:
            self._reply(HTTPStatus.BAD_REQUEST)
        except (OSError, sqlite3.Error):
            self._reply(HTTPStatus.INTERNAL_SERVER_ERROR)

    def _react_get(self, path, views):
        """Return the legacy dispatch path, or None if a response was sent."""
        from .dashboard_runs import ProfileViews
        from ...core.query import QueryNotFound

        route = dashboard_react.page_route(path)
        static = path == '/dashboard-react' or path.startswith('/dashboard-react/')
        if not (route or static):
            return path
        # BaseHTTPRequestHandler normalizes leading //; do not accept aliases
        # of the new routes or match a fragment sent on the wire.
        target = self.requestline.split()[1]
        if not isinstance(views, ProfileViews) or target != self.path or '#' in target:
            self._reply(HTTPStatus.NOT_FOUND)
            return None
        if static:
            entry = dashboard_react.asset(path)
            if entry is None:
                self._reply(HTTPStatus.NOT_FOUND)
            else:
                body, content_type = entry
                self._reply(HTTPStatus.OK, body, content_type=content_type,
                            cache_control='public, max-age=31536000, immutable')
            return None

        assert route is not None
        mode, fallback = route
        operator = self._operator_request()
        # The SPA and Vite bundle use root-relative routes. Keep subpath-mounted
        # operator proxies on the existing renderer until the client supports it.
        if mode == 'legacy' or (operator and self.dashboard.operator_base_path):
            return fallback
        try:
            views.resolve(path)
        except QueryNotFound:
            self._reply(HTTPStatus.NOT_FOUND)
            return None
        except (OSError, ValueError):
            self._reply(HTTPStatus.INTERNAL_SERVER_ERROR)
            return None
        body = dashboard_react.shell()
        if body is None:
            return fallback
        origin = self.dashboard.public_action_origin if operator else self.dashboard.url
        if (self.headers.get_all('Sec-Fetch-Site', []) not in ([], ['none'], ['same-origin'])
                or self.headers.get_all('Origin', []) not in ([], [origin])):
            self._reply(HTTPStatus.FORBIDDEN)
        else:
            self._reply(HTTPStatus.OK, body, html=True, csp=dashboard_react.SHELL_CSP)
        return None

    def do_GET(self):
        if not self._local_request():
            return
        path, _, query = self.path.partition("?")
        if path == '/favicon.ico':
            self._reply(HTTPStatus.NO_CONTENT)
            return
        views = self.dashboard.run_views
        path = self._react_get(path, views)
        if path is None:
            return
        from .dashboard_runs import ProfileViews, page
        from ...core.query import QueryNotFound
        service = re.fullmatch(r'(?:/p/[^/]+)?(/requests|/updates)', path)
        scoped = None
        if service and isinstance(views, ProfileViews):
            try:
                scoped, _ = views.resolve(path)
            except QueryNotFound:
                self._reply(HTTPStatus.NOT_FOUND)
                return
        if service and service[1] == '/requests' and scoped is not None:
            body = _hook_body(self.dashboard.events)
            self._reply(HTTPStatus.OK, scoped._page('诊断（服务级）', body, switch_to='/requests'), html=True)
            return
        if path == '/requests' or (path == '/' and views is None):
            self._reply(HTTPStatus.OK, _render(self.dashboard.events, show_runs=views is not None), html=True)
            return
        if views is None:
            self._reply(HTTPStatus.NOT_FOUND)
            return
        if section := _settings_path(path):
            self._profile_settings(path, section, query)
            return
        from .dashboard_assets import CONFIG_ROUTE, UPDATE_ROUTE, WORKFLOWS
        if UPDATE_ROUTE.fullmatch(path) or CONFIG_ROUTE.fullmatch(path):
            self._asset_request(path, query)
            return
        if path == '/updates' or (service and service[1] == '/updates' and scoped is not None):
            if self.headers.get('Sec-Fetch-Site') in {'cross-site', 'same-site'}:
                self._reply(HTTPStatus.FORBIDDEN)
                return
            params = parse_qs(query, max_num_fields=8) if query.count('&') < 8 else {}
            if params.get('check') == ['1']:
                self.dashboard.update_check.check(params.get('test') == ['1'])
            self._updates_page(scoped)
            return
        # Insights and the inline Run narrative share captured conversation data.
        if (self.headers.get('Sec-Fetch-Site') in {'cross-site', 'same-site'} and
                re.match(r'^(?:/p/[^/]+)?/(?:trajectory(?:/|$)|runs/[0-9a-f]{32}(?:/|$))', path)):
            self._reply(HTTPStatus.FORBIDDEN)
            return
        if _RSI_ENDPOINT.fullmatch(path):
            self._rsi(path, query)
            return
        try:
            action_token = self.dashboard.run_action_token if self._operator_request() else None
            assets = None
            if re.fullmatch(r'(?:/p/[^/]+)?' + WORKFLOWS + r'(?:/tasks)?(?:/[^/]+)?', path):
                origin = self.dashboard.public_action_origin if action_token else self.dashboard.url
                if (self.headers.get_all('Sec-Fetch-Site', []) not in ([], ['none'], ['same-origin'])
                        or self.headers.get_all('Origin', []) not in ([], [origin])):
                    self._reply(HTTPStatus.FORBIDDEN)
                    return
                assets = self.dashboard.running_version, self.dashboard.asset_token
            body = views.render(path, query, action_token=action_token,
                                feedback_token=self.dashboard.feedback_token, pricing=self.dashboard.pricing,
                                assets=assets)
            summary_path = '/' + path.split('/', 3)[-1] if path.startswith('/p/') else path
            if summary_path in PROFILE_SUMMARY_PATHS:
                body = self._profile_summary(views, path, body)
        except QueryNotFound:
            self._reply(HTTPStatus.NOT_FOUND, page('Not found', '<p>No matching committed record.</p>'), html=True)
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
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
        if section := _settings_path(path):
            self._profile_settings(path, section, query, data)
            return
        from .dashboard_assets import CONFIG_ROUTE, UPDATE_ROUTE
        if UPDATE_ROUTE.fullmatch(path) or CONFIG_ROUTE.fullmatch(path):
            self._asset_request(path, query, data)
            return
        if action := re.fullmatch(r'/p/[^/]+/runs/([0-9a-f]{32})/(clarify|interaction|interaction-recover|wake|cancel|retry-ready)', path):
            self._run_action(path, action[1], action[2], query, data)
            return
        if _RSI_ENDPOINT.fullmatch(path):
            self._rsi(path, query, data)
            return
        if path == '/updates/install' and self.dashboard.run_views is not None:
            from .dashboard_updates import install_request
            status = install_request(self.dashboard.update_check, headers=self.headers,
                                     origin=self.dashboard.url, query=query, data=data)
            if status == HTTPStatus.OK:
                self._updates_page()
            else:
                self._reply(status)
            return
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

    def _run_action(self, path, run_id, action, query, data):
        from .dashboard_cancel import submit_cancel
        from .dashboard_clarify import StaleClarify, submit_clarify, valid_browser_submission
        from .dashboard_interaction import submit_interaction, submit_recovery
        from .dashboard_ready import submit_retry
        from .dashboard_runs import ProfileViews
        from .dashboard_wake import detached_retry, request_retry
        from ...core.query import QueryNotFound
        from ...core.run_store import RunConflictError

        views = self.dashboard.run_views
        if not isinstance(views, ProfileViews):
            self._reply(HTTPStatus.NOT_FOUND)
            return
        if not self._operator_request():
            self._reply(HTTPStatus.FORBIDDEN)
            return
        if self.headers.get_all('Content-Type') != ['application/x-www-form-urlencoded']:
            self._reply(HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
            return
        try:
            fields = parse_qs(data.decode('utf-8'), keep_blank_values=True, max_num_fields=96, errors='strict')
            scoped, _ = views.resolve(path)
        except ValueError:
            self._reply(HTTPStatus.BAD_REQUEST)
            return
        except QueryNotFound:
            self._reply(HTTPStatus.NOT_FOUND)
            return
        token = self.dashboard.run_action_token
        origin = self.headers.get('Origin')
        if (not origin or origin != self.dashboard.public_action_origin
                or not valid_browser_submission(self.headers, origin, query, fields, token)):
            self._reply(HTTPStatus.FORBIDDEN)
            return
        try:
            fields.pop('csrf')
            if action == 'cancel':
                submit_cancel(scoped.queries.root, run_id, fields)
                committed = None
            else:
                handler = {'clarify': submit_clarify, 'interaction': submit_interaction,
                           'interaction-recover': submit_recovery, 'wake': request_retry,
                           'retry-ready': submit_retry}[action]
                committed = handler(scoped.queries.store, run_id, fields)
        except (StaleClarify, RunConflictError):
            message = (b'The Run changed or is already terminal. Reload the Run before cancelling.\n'
                       if action == 'cancel' else
                       b'The form changed, expired, or was answered. The first answer is retained. Reload the Run.\n')
            self._reply(HTTPStatus.CONFLICT, message)
            return
        except (ValueError, KeyError):
            self._reply(HTTPStatus.BAD_REQUEST)
            return
        except FileNotFoundError:
            self._reply(HTTPStatus.NOT_FOUND)
            return
        except (ImportError, OSError):
            # A missing kernel/secure store must never fall back to recording the form body.
            self._reply(HTTPStatus.SERVICE_UNAVAILABLE)
            return
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header('Location', '../' + run_id)
        self.send_header('Content-Length', '0')
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        if committed is None:
            return  # Terminal control operation, never a detached wake.
        from ...core.continuation import detached_local
        if action not in ('interaction-recover', 'retry-ready') and detached_local(committed['control']):
            Thread(target=detached_retry, args=(scoped.queries.root, run_id, committed['revision']),
                   daemon=True, name='evolis-dashboard-wake').start()


_PREVIEW_LINK = re.compile(rb'<a href="(/(?!/)[^"]*)"([^>]*>)(.*?)</a>', re.DOTALL)
_PREVIEW_FORM = re.compile(rb'(<form class="controls" method="get" action=")(/(?!/)[^"]*)"')


_OPERATOR_TARGET = re.compile(rb'(<a href="|<form\b[^>]*?\saction=")(/(?!/)[^"]*)"')


def _mount_operator(body, prefix):
    """Mount root-relative template links/forms, not external or relative URLs."""
    return _OPERATOR_TARGET.sub(lambda match: match[1] + prefix + match[2] + b'"', body)


def _mount_preview(body, prefix):
    """Mount the dashboard's generated root-relative navigation and GET forms.

    Templates escape data before interpolation and emit these exact tags. Leave
    external URLs and fragment links unchanged; mark denied local links visibly.
    """
    def allowed(target):
        path = re.split(rb'[?#]', target, maxsplit=1)[0]
        return path.isascii() and _remote_read_route(path.decode('ascii'))

    def anchor(match):
        target, suffix, label = match.groups()
        if not allowed(target):
            return b'<span aria-disabled="true">' + label + ' · 远程预览不可用</span>'.encode()
        return b'<a href="' + prefix + target + b'"' + suffix + label + b'</a>'

    def form(match):
        start, target = match.groups()
        return start + (prefix + target if allowed(target) else prefix + b'/') + b'"'

    return _PREVIEW_FORM.sub(form, _PREVIEW_LINK.sub(anchor, body))


class RemotePreviewHandler(BaseHTTPRequestHandler):
    """Separate dispatcher: no normal-mode handlers or mutable service state."""
    timeout = 5
    log_message = DashboardHandler.log_message

    @property
    def preview(self) -> RemotePreviewServer:
        return cast(RemotePreviewServer, self.server)

    def _reply(self, status, body=b'', *, html=False):
        self.send_response(status)
        self.send_header('Content-Type', ('text/html' if html else 'text/plain') + '; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy',
                         "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; "
                         "base-uri 'none'; form-action 'self'")
        if status == HTTPStatus.METHOD_NOT_ALLOWED:
            self.send_header('Allow', 'GET, HEAD')
        self.end_headers()
        if self.command != 'HEAD' and body:
            self.wfile.write(body)

    def parse_request(self):
        if not super().parse_request():
            return False
        headers = self.headers
        # Tailscale Serve's Unix proxy uses localhost on the wire and overwrites
        # the forwarded host, scheme and authenticated login. Never use these
        # assertions on the normal loopback TCP listener.
        if self.preview.direct is None:
            login = headers.get_all('Tailscale-User-Login') or []
            trusted = (headers.get_all('Host') == ['localhost']
                       and headers.get_all('X-Forwarded-Host') == [self.preview.authority]
                       and headers.get_all('X-Forwarded-Proto') == ['https']
                       and len(login) == 1 and login[0] in self.preview.identities)
        else:
            trusted = (headers.get_all('Host') == [self.preview.authority]
                       and not any(key in headers for key in ('Tailscale-User-Login', 'Forwarded',
                                                             'X-Forwarded-Host', 'X-Forwarded-For',
                                                             'X-Forwarded-Proto'))
                       and self.preview.direct[2](self.client_address) in self.preview.identities)
        fetch_site = headers.get_all('Sec-Fetch-Site')
        # User activation does not survive every navigation or reload. The
        # exception is only for a top-level read, not embedded or scripted fetches.
        linked_document = (self.command == 'GET' and fetch_site in (['same-site'], ['cross-site'])
                           and headers.get_all('Sec-Fetch-Mode') == ['navigate']
                           and headers.get_all('Sec-Fetch-Dest') == ['document'])
        if (not trusted or 'Tailscale-Funnel-Request' in headers
                or headers.get_all('Origin') not in (None, [self.preview.public_origin])
                or (fetch_site not in (None, ['same-origin'], ['none']) and not linked_document)):
            self._reply(HTTPStatus.FORBIDDEN)
            return False
        if self.command not in ('GET', 'HEAD'):
            self._reply(HTTPStatus.METHOD_NOT_ALLOWED)
            return False
        if ('Transfer-Encoding' in headers or headers.get_all('Content-Length') not in (None, ['0'])
                or self.request_version not in ('HTTP/1.0', 'HTTP/1.1')):
            self._reply(HTTPStatus.BAD_REQUEST)
            return False
        return True

    def do_GET(self):
        from ...core.query import QueryNotFound

        target = self.requestline.split()[1]
        path, _, query = target.partition('?')
        if self.preview.direct is not None and self.preview.path_prefix:
            prefix = self.preview.path_prefix
            if path == prefix or path.startswith(prefix + '/'):
                path = path[len(prefix):] or '/'
            else:
                path = ''
        if '#' in target or not _remote_read_route(path):
            self._reply(HTTPStatus.NOT_FOUND)
            return
        try:
            body = self.preview.run_views.render(path, query, allow_trajectory=False)
        except QueryNotFound:
            self._reply(HTTPStatus.NOT_FOUND)
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
            self._reply(HTTPStatus.INTERNAL_SERVER_ERROR)
        else:
            self._reply(HTTPStatus.OK, _mount_preview(body, self.preview.path_prefix.encode('ascii')), html=True)

    do_HEAD = do_GET


def serve(port: int, profile_root=None, *, platform_preview=False, preview_roots=(),
          data_root=None, initial_profile='default', running_version=None, pricing=None) -> None:
    with DashboardServer(port, profile_root, platform_preview=platform_preview, preview_roots=preview_roots,
                         data_root=data_root, initial_profile=initial_profile, running_version=running_version,
                         pricing=pricing) as server:
        print(f"{server.url}/", flush=True)
        server.serve_forever()
