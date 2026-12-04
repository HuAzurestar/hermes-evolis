import unittest
from decimal import Decimal

from evolis.core.cost import PackagedCostCatalog
from evolis.ports.cost import CostCatalog, TokenRates
from evolis.ports.trajectory import TokenUsage, TrajectoryCost

_MODEL = 'claude-sonnet-4-6'


class CostCatalogTests(unittest.TestCase):
    def test_exact_packaged_rates(self):
        catalog: CostCatalog = PackagedCostCatalog()
        self.assertEqual(catalog.get_rates('anthropic', _MODEL),
                         TokenRates(Decimal(3), Decimal(15), Decimal('0.30'), Decimal('3.75')))
        for provider, model in (('openrouter', _MODEL), ('Anthropic', _MODEL), ('anthropic', _MODEL + '-unknown')):
            with self.subTest(provider=provider, model=model):
                self.assertIsNone(catalog.get_rates(provider, model))

    def test_all_disjoint_buckets_priced_once_and_source_recorded(self):
        catalog = PackagedCostCatalog()
        billable = dict(input=1_000_000, output=2_000_000, cache_read=3_000_000, cache_write=4_000_000)
        cost = catalog.price_usage('anthropic', _MODEL, TokenUsage(**billable, reasoning=1_000_000))
        self.assertEqual(cost, TrajectoryCost(usd=48.90, source='evolis.packaged_token_prices/v1'))
        self.assertEqual(cost, catalog.price_usage('anthropic', _MODEL, TokenUsage(**billable)))

    def test_unknown_usage_and_unknown_price_are_not_zero(self):
        catalog = PackagedCostCatalog()
        billable = dict(input=0, output=0, cache_read=0, cache_write=0)
        usage = TokenUsage(**billable)
        cost = catalog.price_usage('anthropic', _MODEL, usage)
        self.assertEqual(cost, TrajectoryCost(usd=0, source=catalog.source))
        self.assertIsNone(catalog.price_usage('unknown', _MODEL, usage))
        self.assertIsNone(catalog.price_usage('anthropic', _MODEL, None))
        for missing in billable:
            with self.subTest(missing=missing):
                incomplete = TokenUsage(**{key: value for key, value in billable.items() if key != missing})
                self.assertIsNone(catalog.price_usage('anthropic', _MODEL, incomplete))
