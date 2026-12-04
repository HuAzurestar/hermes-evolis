"""Opt-in routes and packaged Vite files for the local Dashboard handler."""

import re
from collections.abc import Callable
from html.parser import HTMLParser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from evolis.core.query import QueryNotFound

from .dashboard_deprecation import ResponseOptions, send_response

__all__ = ['ASSET_PREFIX', 'BUNDLE_ROOT', 'SHELL_CSP', 'asset', 'dispatch', 'page_route', 'shell']

BUNDLE_ROOT = Path(__file__).resolve().parent / 'static' / 'react'
ASSET_PREFIX = '/dashboard-react/assets/'
_ROUTE = re.compile(
    r'(/p/[a-z0-9][a-z0-9_-]{0,63})/(next|legacy)'
    r'(/runs(?:/[0-9a-f]{32})?|/insights|/approvals|/system)?'
)
# The legacy dashboard has no standalone approvals or system panel. Its Run
# list leads to the existing approval controls, and Updates covers versioning.
_LEGACY = {'': '/platform-preview', '/insights': '/trajectory',
           '/approvals': '/runs', '/system': '/updates'}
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
    return match[2], match[1] + _LEGACY.get(route, route)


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
        entry = _asset_file(path)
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


def _serve_page(
    handler: BaseHTTPRequestHandler, path: str, fallback: str, resolve: Callable[[str], object], origin: str,
) -> str | None:
    try:
        resolve(path)
    except QueryNotFound:
        send_response(handler, HTTPStatus.NOT_FOUND, b'')
        return None
    except (OSError, ValueError):
        send_response(handler, HTTPStatus.INTERNAL_SERVER_ERROR, b'')
        return None
    body = shell()
    if body is None:
        return fallback
    if (handler.headers.get_all('Sec-Fetch-Site', []) not in ([], ['none'], ['same-origin'])
            or handler.headers.get_all('Origin', []) not in ([], [origin])):
        send_response(handler, HTTPStatus.FORBIDDEN, b'')
    else:
        send_response(handler, HTTPStatus.OK, body, ResponseOptions(html=True, csp=SHELL_CSP))
    return None


def dispatch(
    handler: BaseHTTPRequestHandler, path: str, *, resolve: Callable[[str], object] | None, origin: str | None,
) -> str | None:
    """Return a legacy dispatch path, or None after sending a response.

    A missing resolver disables React routes. A missing origin denotes an
    operator subpath mount, which can only use the legacy page renderer.
    """
    route = page_route(path)
    static = path == '/dashboard-react' or path.startswith('/dashboard-react/')
    if route is None and not static:
        return path
    # The HTTP handler normalizes leading //; reject aliases and wire fragments.
    target = handler.requestline.split()[1]
    if resolve is None or target != handler.path or '#' in target:
        send_response(handler, HTTPStatus.NOT_FOUND, b'')
    elif static:
        _serve_asset(handler, path)
    elif route is not None:
        mode, fallback = route
        if mode == 'legacy' or origin is None:
            return fallback
        return _serve_page(handler, path, fallback, resolve, origin)
    return None
