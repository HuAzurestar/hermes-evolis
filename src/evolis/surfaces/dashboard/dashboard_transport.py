"""Shared framing rules for the legacy Dashboard POST handlers."""

import re
from email.message import Message
from http import HTTPStatus

__all__ = ['post_body_size']


def post_body_size(headers: Message, limit: int) -> int | HTTPStatus:
    lengths = headers.get_all('Content-Length', [])
    if 'Transfer-Encoding' in headers or len(lengths) != 1 or not re.fullmatch(r'[0-9]+', lengths[0]):
        return HTTPStatus.BAD_REQUEST
    digits = lengths[0].lstrip('0') or '0'
    if len(digits) > len(str(limit)) or int(digits) > limit:
        return HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    return int(digits)
