"""Read-only model pricing lookup, independent of trajectory storage."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

__all__ = ['CostCatalog', 'TokenRates']


@dataclass(frozen=True)
class TokenRates:
    """USD per million tokens in disjoint billing buckets.

    Output includes reasoning tokens; they are not priced again separately.
    """

    input_tokens: Decimal
    output_tokens: Decimal
    cache_read_tokens: Decimal
    cache_write_tokens: Decimal


class CostCatalog(Protocol):
    def get_rates(self, provider: str, model: str) -> TokenRates | None:
        """Look up rates; None means unknown, not zero cost."""
        ...
