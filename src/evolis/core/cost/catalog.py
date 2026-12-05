"""Versioned, offline token pricing for exact provider/model pairs."""

from collections.abc import Mapping
from decimal import Decimal
from functools import cache
from importlib.resources import files
from types import MappingProxyType
from typing import Annotated, Protocol, cast

from pydantic import BaseModel, ConfigDict, StringConstraints
from ruamel.yaml import YAML

from evolis.ports.cost import TokenRates
from evolis.ports.trajectory import TokenUsage, TrajectoryCost

__all__ = ['PackagedCostCatalog']

_Price = Annotated[str, StringConstraints(pattern=r'^[0-9]+(?:\.[0-9]+)?$', max_length=24)]
_Key = Annotated[str, StringConstraints(pattern=r'^[^\s\x00-\x1f\x7f]+$', max_length=512)]
_MILLION = Decimal(1_000_000)


class _RateRow(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

    input_tokens: _Price
    output_tokens: _Price
    cache_read_tokens: _Price
    cache_write_tokens: _Price

    def token_rates(self) -> TokenRates:
        return TokenRates(Decimal(self.input_tokens), Decimal(self.output_tokens),
                          Decimal(self.cache_read_tokens), Decimal(self.cache_write_tokens))


class _PriceTable(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

    source: _Key
    rates: dict[_Key, dict[_Key, _RateRow]]


class _YamlLoader(Protocol):
    def load(self, stream: str) -> object: ...


@cache
def _load_prices() -> tuple[str, Mapping[tuple[str, str], TokenRates]]:
    package = __name__.rpartition('.')[0]
    text = files(package).joinpath('model_prices.yaml').read_text(encoding='utf-8')
    parser = YAML(typ='safe', pure=True)
    parser.allow_duplicate_keys = False
    table = _PriceTable.model_validate(cast(_YamlLoader, parser).load(text))
    return table.source, MappingProxyType({
        (provider, model): row.token_rates()
        for provider, models in table.rates.items() for model, row in models.items()
    })


class PackagedCostCatalog:
    """Read-only CostCatalog backed by the installed YAML price snapshot."""

    @property
    def source(self) -> str:
        return _load_prices()[0]

    def get_rates(self, provider: str, model: str) -> TokenRates | None:
        return _load_prices()[1].get((provider, model))

    def price_usage(self, provider: str, model: str, usage: TokenUsage | None) -> TrajectoryCost | None:
        """Price normalized usage only when the caller knows the YAML rate scope applies.

        Every billing count must be reported, including explicit zeroes. Output
        already includes reasoning. Unknown pairs or incomplete usage are unpriced.
        """
        rates = self.get_rates(provider, model)
        if rates is None or usage is None:
            return None
        if usage.input is None or usage.output is None or usage.cache_read is None or usage.cache_write is None:
            return None
        usd = (usage.input * rates.input_tokens + usage.output * rates.output_tokens
               + usage.cache_read * rates.cache_read_tokens + usage.cache_write * rates.cache_write_tokens) / _MILLION
        return TrajectoryCost(usd=float(usd), source=self.source)
