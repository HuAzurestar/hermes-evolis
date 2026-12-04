"""Opt-in routes and packaged Vite files for the local Dashboard handler."""

from html.parser import HTMLParser
from pathlib import Path
import re


BUNDLE_ROOT = Path(__file__).resolve().parent / 'static' / 'react'
ASSET_PREFIX = '/dashboard-react/assets/'
_ROUTE = re.compile(
    r'(/p/[a-z0-9][a-z0-9_-]{0,63})/(next|legacy)'
    r'(/runs(?:/[0-9a-f]{32})?|/insights|/approvals|/system)?'
)
# The legacy dashboard has no standalone approvals or system panel. Its Run
# list leads to the existing approval controls, and Updates covers versioning.
_LEGACY = {None: '/platform-preview', '/insights': '/trajectory',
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


def page_route(path):
    match = _ROUTE.fullmatch(path)
    if match:
        scope, mode, route = match.groups()
        return mode, scope + _LEGACY.get(route, route)
    return None


def _asset_file(path):
    if not path.startswith(ASSET_PREFIX):
        return None
    name = path[len(ASSET_PREFIX):]
    match = _ASSET.fullmatch(name)
    if not match or match[2] not in _MEDIA_TYPES:
        return None
    return BUNDLE_ROOT / 'assets' / name, _MEDIA_TYPES[match[2]]


def _regular_file(path):
    # A packaged file must be a regular file at its declared path, not an
    # alias to another location (including symlinked parent directories).
    try:
        return path.is_file() and path.resolve(strict=True) == path
    except (OSError, RuntimeError):
        return False


def asset(path):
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
    def __init__(self):
        super().__init__()
        self.has_module = False
        self.required = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'script' and attrs.get('type') == 'module':
            self.has_module = True
            self.required.append((attrs.get('src') or '', 'js'))
        elif tag == 'link' and (rel := attrs.get('rel')) in ('stylesheet', 'modulepreload'):
            self.required.append((attrs.get('href') or '', 'css' if rel == 'stylesheet' else 'js'))


def shell():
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
