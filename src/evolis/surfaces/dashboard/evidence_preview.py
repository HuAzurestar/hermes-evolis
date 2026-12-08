"""Shared bounded text preview for a committed Evidence file reference."""

from codecs import getincrementaldecoder
from pathlib import Path

from evolis.core.checkout_evidence import validate_file
from evolis.core.query import QueryNotFound

__all__ = ['preview_file']

_LIMIT = 64 * 1024
_THREE_BYTE_LEAD = 0xE0
_FOUR_BYTE_LEAD = 0xF0


def _decode(data: bytes) -> str:
    decoder = getincrementaldecoder('utf-8')()
    prefix = decoder.decode(data[:_LIMIT], final=len(data) <= _LIMIT)
    pending, _ = decoder.getstate()
    if pending:
        first = pending[0]
        width = 2 if first < _THREE_BYTE_LEAD else 3 if first < _FOUR_BYTE_LEAD else 4
        decoder.decode(data[_LIMIT:_LIMIT + width - len(pending)], final=True)
    return prefix


def preview_file(root: Path, reference: str) -> tuple[str | None, bool]:
    try:
        with validate_file(root, reference).open('rb') as stream:
            data = stream.read(_LIMIT + 3)
    except (OSError, ValueError) as exc:
        raise QueryNotFound('Evidence not available') from exc
    truncated = len(data) > _LIMIT
    try:
        return _decode(data), truncated
    except UnicodeDecodeError:
        return None, truncated
