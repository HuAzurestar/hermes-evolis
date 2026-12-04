"""Local Dashboard response headers, including legacy trajectory deprecation."""

import re
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs

__all__ = ['ResponseOptions', 'response_headers', 'send_response']

_SECURITY_HEADERS = (
    ('Cache-Control', 'no-store'),
    ('X-Content-Type-Options', 'nosniff'),
    ('Content-Security-Policy',
     "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; form-action 'self'"),
)


def response_headers(*, status: HTTPStatus, html: bool, request_target: str) -> tuple[tuple[str, str], ...]:
    if html and status == HTTPStatus.OK:
        path, _, query = request_target.partition('?')
        if (re.fullmatch(r'(?:/p/[^/]+)?/trajectory', path)
                and parse_qs(query, keep_blank_values=True).get('view', [''])[-1] == 'legacy'):
            # RFC 9745 structured date, 2026-12-03 UTC (v0.4 announcement).
            return (*_SECURITY_HEADERS, ('Deprecation', '@1796256000'))
    return _SECURITY_HEADERS


_OPERATOR_TARGET = re.compile(rb'(<a href="|<form\b[^>]*?\saction=")(/(?!/)[^"]*)"')


@dataclass(frozen=True)
class ResponseOptions:
    html: bool = False
    refresh: str | None = None
    location: str | None = None
    filename: str | None = None
    content_type: str | None = None
    cache_control: str = 'no-store'
    csp: str | None = None


_DEFAULT_OPTIONS = ResponseOptions()


def send_response(
    handler: BaseHTTPRequestHandler, status: HTTPStatus, body: bytes,
    options: ResponseOptions = _DEFAULT_OPTIONS, *, operator_prefix: str = '',
) -> None:
    refresh = options.refresh
    if options.html and operator_prefix:
        prefix = operator_prefix.encode('ascii')
        body = _OPERATOR_TARGET.sub(lambda match: match[1] + prefix + match[2] + b'"', body)
        if refresh and refresh.startswith('/') and not refresh.startswith('//'):
            refresh = operator_prefix + refresh
    handler.send_response(status)
    media_type = 'application/json' if options.filename else 'text/html' if options.html else 'text/plain'
    handler.send_header('Content-Type', options.content_type or media_type + '; charset=utf-8')
    if options.filename:
        handler.send_header('Content-Disposition', f'attachment; filename="{options.filename}"')
    if options.location:
        handler.send_header('Location', options.location)
    handler.send_header('Content-Length', str(len(body)))
    overrides = {'Cache-Control': options.cache_control, 'Content-Security-Policy': options.csp}
    for name, value in response_headers(status=status, html=options.html, request_target=handler.path):
        handler.send_header(name, overrides.get(name) or value)
    if refresh:
        handler.send_header('Refresh', '1; url=' + refresh)
    handler.end_headers()
    handler.wfile.write(body)
