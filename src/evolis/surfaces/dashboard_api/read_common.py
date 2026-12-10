"""Shared read-only helpers for the Dashboard wire projections."""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from datetime import datetime, timezone

from evolis.core.trajectory.trajectory import redact

__all__ = ['aware_time', 'is_preview', 'page_items', 'page_window', 'read_cursor', 'safe_identifier', 'safe_text']

_MAX_TEXT = 2048
_CURSOR_FIELDS = 2
_PRIVATE_TEXT = re.compile(r'\\|(?:password|passphrase|secret|credentials?|token|api.key)', re.I)
# Guard a path's start rather than every slash: src/foo.py is not a local locator.
_PATH_TEXT = re.compile(r'(?<![\w./-])(?:/\S|~[\w.-]*/|[a-z]:[/\\]|file://)', re.I)
_UNSCOPED_LOCATOR = re.compile(r'\b[a-z][a-z0-9+.-]*://|(?<![\w./-])\.\./', re.I)


def aware_time(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError:
            return None
    if not isinstance(value, datetime) or value.utcoffset() is None:
        return None
    try:
        return value.astimezone(timezone.utc)
    except OverflowError:
        return None


def is_preview(views):
    # The HTTP boundary still decides whether a preview Profile/resource is visible.
    return not views.integrations_enabled


def safe_identifier(value, *, pattern=r'[A-Za-z0-9][A-Za-z0-9_.+-]{0,127}'):
    return value if isinstance(value, str) and re.fullmatch(pattern, value) and redact(value) == value else None


def safe_text(value):
    # Fail closed on redaction; choices are submitted verbatim and must not be rewritten.
    if not isinstance(value, str) or not (1 <= len(value) <= _MAX_TEXT) or not value.isprintable():
        return None
    if redact(value) != value or any(p.search(value) for p in (_PRIVATE_TEXT, _PATH_TEXT, _UNSCOPED_LOCATOR)):
        return None
    return value if value.strip() else None


def _cursor_scope(views, resource):
    encoded = json.dumps([str(views.queries.root), views.profile, is_preview(views), resource],
                         sort_keys=True, separators=(',', ':')).encode()
    return hashlib.sha256(encoded).hexdigest()


def _cursor_anchor(cursor, scope):
    try:
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,1024}', cursor):
            raise ValueError
        value = json.loads(base64.b64decode(cursor + '=' * (-len(cursor) % 4), altchars=b'-_', validate=True))
        if (not isinstance(value, list) or len(value) != _CURSOR_FIELDS
                or value[0] != scope or not isinstance(value[1], str)):
            raise ValueError
        return value[1]
    except (ValueError, binascii.Error) as exc:
        raise ValueError('Invalid cursor') from exc


def read_cursor(views, resource, params):
    if (cursor := params.get('cursor')) is not None:
        return _cursor_anchor(cursor, _cursor_scope(views, resource))
    return None


def page_window(views, resource, rows, limit, *, identity):
    items = rows[:limit]
    next_cursor = None
    if len(rows) > limit:
        payload = json.dumps([_cursor_scope(views, resource), identity(items[-1])], separators=(',', ':')).encode()
        next_cursor = base64.urlsafe_b64encode(payload).decode().rstrip('=')
    return {'items': items, 'next_cursor': next_cursor}


def page_items(views, resource, rows, params, *, identity):
    """A continuation is scoped to one visible resource and its normalized filters."""
    start = 0
    if (anchor := read_cursor(views, resource, params)) is not None:
        start = next((index + 1 for index, row in enumerate(rows) if identity(row) == anchor), 0)
        if not start:
            raise ValueError('Cursor no longer identifies an item')
    limit = params.get('limit', 50)
    return page_window(views, resource, rows[start:start + limit + 1], limit, identity=identity)
