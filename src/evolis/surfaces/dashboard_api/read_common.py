"""Shared read-only helpers for the Dashboard wire projections."""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from datetime import datetime, timezone

from evolis.core.trajectory.trajectory import redact

__all__ = ['aware_time', 'is_preview', 'page_items', 'safe_identifier', 'safe_text']

_MAX_TEXT = 2048
_CURSOR_FIELDS = 2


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
    if redact(value) != value or re.search(r'[/\\]|(?:password|passphrase|secret|credentials?|token|api.key)',
                                           value, re.I):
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


def page_items(views, resource, rows, params, *, identity):
    """A continuation is scoped to one visible resource and its normalized filters."""
    scope = _cursor_scope(views, resource)
    start = 0
    if (cursor := params.get('cursor')) is not None:
        anchor = _cursor_anchor(cursor, scope)
        start = next((index + 1 for index, row in enumerate(rows) if identity(row) == anchor), 0)
        if not start:
            raise ValueError('Cursor no longer identifies an item')
    end = start + params.get('limit', 50)
    items = rows[start:end]
    next_cursor = None
    if end < len(rows):
        payload = json.dumps([scope, identity(items[-1])], separators=(',', ':')).encode()
        next_cursor = base64.urlsafe_b64encode(payload).decode().rstrip('=')
    return {'items': items, 'next_cursor': next_cursor}
