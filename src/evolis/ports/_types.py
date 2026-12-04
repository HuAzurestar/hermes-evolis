"""Data-only payload types shared by the Python ports."""

from collections.abc import Mapping, Sequence
from typing import TypeAlias

JsonValue: TypeAlias = (
    str | int | float | bool | None | Mapping[str, 'JsonValue'] | Sequence['JsonValue']
)
JsonObject: TypeAlias = Mapping[str, JsonValue]