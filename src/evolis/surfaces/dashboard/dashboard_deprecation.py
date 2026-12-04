"""HTTP deprecation metadata for successful legacy trajectory responses."""

import re
from http import HTTPStatus
from urllib.parse import parse_qs

__all__ = ['response_headers']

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
