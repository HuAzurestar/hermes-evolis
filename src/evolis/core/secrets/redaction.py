"""Literal erasure for a single trusted credential use, before result publication."""

from collections.abc import Iterable
from typing import TypeAlias

__all__ = ['JsonValue', 'erase_exact']

JsonValue: TypeAlias = 'dict[str, JsonValue] | list[JsonValue] | str | int | float | bool | None'


def _erase_text(value: str, literals: tuple[str, ...]) -> str:
    # Deleting matches can join fragments into another match; never return a
    # string containing an original value. Discard the whole field in that case.
    for literal in literals:
        value = value.replace(literal, '')
    return '' if any(literal in value for literal in literals) else value


def _erase_object(value: dict[str, JsonValue], literals: tuple[str, ...]) -> dict[str, JsonValue]:
    erased: dict[str, JsonValue] = {}
    for key, item in value.items():
        safe_key = _erase_text(key, literals)
        if safe_key in erased:
            raise ValueError('Result keys collide after credential erasure.')
        erased[safe_key] = _erase(item, literals)
    return erased


def _erase(value: JsonValue, literals: tuple[str, ...]) -> JsonValue:
    if isinstance(value, str):
        return _erase_text(value, literals)
    if isinstance(value, dict):
        return _erase_object(value, literals)
    if isinstance(value, list):
        return [_erase(item, literals) for item in value]
    return value


def erase_exact(value: JsonValue, credentials: Iterable[str]) -> JsonValue:
    """Erase nonempty raw values from decoded JSON keys and text recursively.

    Supply only values used by the current consumer. This does not normalize or
    decode encoded output, retain a registry, or replace ordinary log scrubbing.
    Do not publish unsanitized output when erasure fails.
    """
    literals = tuple(sorted({item for item in credentials if item}, key=lambda item: (-len(item), item)))
    return _erase(value, literals) if literals else value
