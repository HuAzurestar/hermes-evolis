"""Profile routes and packaged Vite files for the operator Dashboard."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from html import escape
from html.parser import HTMLParser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

from evolis.core.query import QueryNotFound

from .dashboard_deprecation import ResponseOptions, send_response

if TYPE_CHECKING:
    from .dashboard import DashboardServer
    from .dashboard_runs import ProfileViews

__all__ = ['ASSET_PREFIX', 'BUNDLE_ROOT', 'Mount', 'SHELL_CSP', 'asset', 'dispatch', 'legacy_links', 'page_route',
           'request_mount', 'shell']

BUNDLE_ROOT = Path(__file__).resolve().parent / 'static' / 'react'
ASSET_PREFIX = '/dashboard-react/assets/'
_PAGE = r'/runs(?:/[0-9a-f]{32})?|/insights|/approvals|/system|/projects|/train'
_SCOPE = r'/p/[a-z0-9][a-z0-9_-]{0,63}'
_ROUTE = re.compile(rf'({_SCOPE})(?:/(next|legacy))?({_PAGE})?')
_ENTRY_ATTRIBUTE = re.compile(rb'((?:src|href)=")\./assets/')
_LEGACY_LINK = re.compile(rb'((?:href|action)="/p/[a-z0-9][a-z0-9_-]{0,63})(/runs(?:/[0-9a-f]{32})?)(?=[?#"])')
# The legacy dashboard has no standalone approvals or system panel. Its Run
# list leads to the existing approval controls, and Updates covers versioning.
_LEGACY = {'': '/platform-preview', '/insights': '/trajectory',
           '/approvals': '/runs', '/system': '/updates', '/train': '/runs'}
_ASSET = re.compile(r'([A-Za-z0-9_][A-Za-z0-9_.-]*-[A-Za-z0-9_-]{8,})\.([a-z0-9]+)')
_MEDIA_TYPES = {
    'js': 'text/javascript; charset=utf-8', 'css': 'text/css; charset=utf-8',
    'svg': 'image/svg+xml', 'png': 'image/png', 'jpg': 'image/jpeg',
    'jpeg': 'image/jpeg', 'webp': 'image/webp', 'avif': 'image/avif',
    'gif': 'image/gif', 'ico': 'image/x-icon', 'woff': 'font/woff', 'woff2': 'font/woff2',
}
SHELL_CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; "
             "connect-src 'self'; img-src 'self'; font-src 'self'; "
             "base-uri 'none'; frame-ancestors 'none'; form-action 'self'")


def page_route(path: str) -> tuple[str, str] | None:
    match = _ROUTE.fullmatch(path)
    if match is None:
        return None
    route = match.group(3) or ''
    return match[2] or 'default', match[1] + _LEGACY.get(route, route)


def legacy_links(body: bytes) -> bytes:
    return _LEGACY_LINK.sub(rb'\1/legacy\2', body)


def _asset_file(path: str) -> tuple[Path, str] | None:
    if not path.startswith(ASSET_PREFIX):
        return None
    name = path[len(ASSET_PREFIX):]
    match = _ASSET.fullmatch(name)
    if not match or match[2] not in _MEDIA_TYPES:
        return None
    return BUNDLE_ROOT / 'assets' / name, _MEDIA_TYPES[match[2]]


def _regular_file(path: Path) -> bool:
    # A packaged file must be a regular file at its declared path, not an
    # alias to another location (including symlinked parent directories).
    try:
        return path.is_file() and path.resolve(strict=True) == path
    except (OSError, RuntimeError):
        return False


def asset(path: str) -> tuple[bytes, str] | None:
    entry = _asset_file(path)
    if entry is not None:
        file, media_type = entry
        if _regular_file(file):
            try:
                return file.read_bytes(), media_type
            except OSError:
                pass
    return None


class _EntryPoints(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.has_module = False
        self.required: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == 'script' and attributes.get('type') == 'module':
            self.has_module = True
            self.required.append((attributes.get('src') or '', 'js'))
        elif tag == 'link' and (rel := attributes.get('rel')) in ('stylesheet', 'modulepreload'):
            self.required.append((attributes.get('href') or '', 'css' if rel == 'stylesheet' else 'js'))


def shell() -> bytes | None:
    index = BUNDLE_ROOT / 'index.html'
    if not _regular_file(index):
        return None
    try:
        body = index.read_bytes()
        entries = _EntryPoints()
        entries.feed(body.decode('utf-8'))
        entries.close()
    except (OSError, ValueError):
        return None
    if not entries.has_module:
        return None
    for path, extension in entries.required:
        entry = _asset_file(ASSET_PREFIX + path.removeprefix('./assets/')) if path.startswith('./assets/') else None
        if entry is None or entry[1] != _MEDIA_TYPES[extension] or not _regular_file(entry[0]):
            return None
    return body


def _serve_asset(handler: BaseHTTPRequestHandler, path: str) -> None:
    entry = asset(path)
    if entry is None:
        send_response(handler, HTTPStatus.NOT_FOUND, b'')
        return
    body, content_type = entry
    options = ResponseOptions(content_type=content_type, cache_control='public, max-age=31536000, immutable')
    send_response(handler, HTTPStatus.OK, body, options)


@dataclass(frozen=True)
class Mount:
    origin: str
    prefix: str = ''
    csrf: str = ''
    production: bool = False

    def allows_page(self, handler: BaseHTTPRequestHandler) -> bool:
        return (handler.headers.get_all('Sec-Fetch-Site', []) in ([], ['none'], ['same-origin'])
                and handler.headers.get_all('Origin', []) in ([], [self.origin]))

    def render(self, body: bytes) -> bytes:
        metadata = (f'<meta name="evolis-base" content="{escape(self.prefix)}">'
                    f'<meta name="evolis-csrf" content="{escape(self.csrf)}">').encode()
        body = _ENTRY_ATTRIBUTE.sub(rb'\1' + (self.prefix + ASSET_PREFIX).encode('ascii'), body)
        return body.replace(b'<head>', b'<head>' + metadata, 1)


def _serve_page(handler: BaseHTTPRequestHandler, path: str, body: bytes, mount: Mount,
                resolve: Callable[[str], object]) -> None:
    try:
        resolve(path)
    except QueryNotFound:
        send_response(handler, HTTPStatus.NOT_FOUND, b'')
    except (OSError, ValueError):
        send_response(handler, HTTPStatus.INTERNAL_SERVER_ERROR, b'')
    else:
        send_response(handler, HTTPStatus.OK, mount.render(body), ResponseOptions(html=True, csp=SHELL_CSP))


def request_mount(dashboard: 'DashboardServer', *, operator: bool, production: bool) -> Mount:
    if operator:
        return Mount(dashboard.public_action_origin, dashboard.operator_base_path,
                     dashboard.run_action_token if production else '', production)
    return Mount(dashboard.url, production=production)


def dispatch(
    handler: BaseHTTPRequestHandler, path: str, *, views: 'ProfileViews | None', mount: Mount,
) -> str | None:
    """Return a legacy dispatch path, or None after sending a response."""
    try:
        scope = views.resolve('/')[0].scope if views and mount.production and path in ('/', '/runs', '/legacy') else ''
    except QueryNotFound:
        send_response(handler, HTTPStatus.NOT_FOUND, b'')
        return None
    except (OSError, ValueError):
        send_response(handler, HTTPStatus.INTERNAL_SERVER_ERROR, b'')
        return None
    route = page_route(scope + ('/runs' if path == '/' else path) if scope else path)
    static = path == '/dashboard-react' or path.startswith('/dashboard-react/')
    if route is None and not static:
        return path
    if route is not None and route[0] == 'default' and (not mount.production or path.endswith('/projects')):
        return path
    # The HTTP handler normalizes leading //; reject aliases and wire fragments.
    target = handler.requestline.split()[1]
    if views is None or target != handler.path or '#' in target:
        send_response(handler, HTTPStatus.NOT_FOUND, b'')
    elif static:
        _serve_asset(handler, path)
    elif route is not None:
        return _dispatch_page(handler, route, views.resolve, mount, scope)
    return None


def _dispatch_page(handler: BaseHTTPRequestHandler, route: tuple[str, str],
                   resolve: Callable[[str], object], mount: Mount, redirect_scope: str) -> str | None:
    path, _, params = handler.path.partition('?')
    mode, fallback = route
    if mode == 'legacy':
        return fallback
    body = shell() if mount.production or not mount.prefix else None
    if body is None:
        return path if redirect_scope else fallback
    if not mount.allows_page(handler):
        send_response(handler, HTTPStatus.FORBIDDEN, b'')
    elif redirect_scope or re.fullmatch(_SCOPE, path):
        query = quote(params, safe="=&+;%/:?@!$'()*,-._~[]")
        location = mount.prefix + (redirect_scope or path) + '/runs' + ('?' + query if query else '')
        send_response(handler, HTTPStatus.TEMPORARY_REDIRECT, b'', ResponseOptions(location=location))
    else:
        _serve_page(handler, fallback, body, mount, resolve)
    return None
