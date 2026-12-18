"""Offline aggregation of normalized terminal and model-usage events."""

from collections import Counter
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation

from .trajectory import INDEX_DIMENSIONS, OUTCOMES, TOKEN_FIELDS

_RATE_KEY_SIZE = 2
BILLABLE = TOKEN_FIELDS[:-1]  # Reasoning is a reported subset of output, not priced twice.
_MILLION = Decimal(1_000_000)
ANNOTATION = 'rsi.annotation'
CACHE_FIELDS = ('input_tokens', 'cache_read_tokens', 'cache_write_tokens')
WASTED_OUTCOMES = frozenset(('error', 'denied', 'interrupted'))


def checkout_action(event, resolve_payload=None):
    """Return only the known action of an observed, published checkout."""
    if (event['track'], event['kind']) != ('evolis', 'task.checkout'):
        return None
    known = ('claim', 'attempt', 'success', 'fail', 'blocked', 'revise')
    indexed = event.get('checkout_action')
    if indexed in known:
        return indexed
    payload = event.get('payload')
    if 'payload_ref' in event and resolve_payload is not None:
        payload = resolve_payload(event)
    decision = payload.get('decision') if isinstance(payload, Mapping) else None
    action = decision.get('action') if isinstance(decision, Mapping) else None
    return action if action in known else None


def _decimal(value):
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError('rates must be finite nonnegative decimals') from exc
    if not parsed.is_finite() or parsed < 0:
        raise ValueError('rates must be finite nonnegative decimals')
    return parsed


class Pricing:
    """Map provider/model pairs to USD per million tokens for four disjoint buckets."""
    def __init__(self, rates, *, usd_to_cny=None):
        self.rates = {}
        for key, row in rates.items():
            if (not isinstance(key, tuple) or len(key) != _RATE_KEY_SIZE
                    or not all(isinstance(k, str) and k for k in key)
                    or not isinstance(row, Mapping) or set(row) != set(BILLABLE)):
                raise ValueError('each price needs a provider, model, and all four billing rates')
            self.rates[key] = {name: _decimal(value) for name, value in row.items()}
        self.usd_to_cny = None if usd_to_cny is None else _decimal(usd_to_cny)

    def usd(self, event):
        row = self.rates.get((event.get('provider'), event.get('model')))
        if row is None:
            return None
        parts = []
        for name, rate in row.items():
            amount = event['usage'][name]
            if rate and amount is None:
                return None
            parts.append((amount or 0) * rate)
        return sum(parts, Decimal(0)) / _MILLION


class _Rollup:
    def __init__(self):
        self.outcomes = dict.fromkeys(sorted(OUTCOMES), 0)
        self.tokens = dict.fromkeys(TOKEN_FIELDS, 0)
        self.reported = dict.fromkeys(TOKEN_FIELDS, 0)
        self.runtimes, self.models, self.providers = Counter(), Counter(), Counter()
        self.durations = []
        self.usage_count = self.priced = 0
        self.usd = Decimal(0)
        self.checkouts = self.checkout_actions = self.rework = 0
        self.wasted = self.tool_finishes = self.tool_outcomes = 0
        self.cache_rows = self.cache_read = self.cache_input = 0
        self.feedback = dict.fromkeys(sorted(OUTCOMES), 0)

    def add(self, event, outcome_kind, pricing, action):
        kind, track, outcome = event['kind'], event['track'], event.get('outcome')
        if (track, kind) == ('evolis', 'task.checkout'):
            self.checkouts += 1
            self.checkout_actions += action is not None
            self.rework += action == 'revise'
        if (track, kind) == ('evolis', ANNOTATION) and outcome in OUTCOMES:
            self.feedback[outcome] += 1
        # Count host calls, not their projected business tool events a second time.
        if (track, kind) == ('agent', 'tool.finished'):
            self.tool_finishes += 1
            self.tool_outcomes += outcome in OUTCOMES
            self.wasted += outcome in WASTED_OUTCOMES
        if event['kind'] == outcome_kind and event.get('outcome') in OUTCOMES:
            self.outcomes[event['outcome']] += 1
            if event['duration_ms'] is not None:
                self.durations.append(event['duration_ms'])
        # Only normalized usage events count. Turn, Run and tool events may also
        # hold usage in their raw payload; that is not an independent bill.
        if event['kind'] == 'llm.usage' and event['track'] == 'agent':
            self.usage_count += 1
            # Only use complete rows; absence of a bucket is not a reported zero.
            inputs = [event['usage'].get(key) for key in CACHE_FIELDS]
            if all(value is not None for value in inputs):
                self.cache_rows += 1
                self.cache_read += inputs[1]
                self.cache_input += sum(inputs)
            self.providers[event.get('provider')] += 1
            self.models[event.get('model')] += 1
            self.runtimes[event.get('agent_runtime')] += 1
            for name, count in event['usage'].items():
                if count is not None:
                    self.tokens[name] += count
                    self.reported[name] += 1
            usd = pricing.usd(event) if pricing is not None else None
            if usd is not None:
                self.priced += 1
                self.usd += usd

    def result(self, pricing):
        total = sum(self.outcomes.values())
        self.durations.sort()
        n = len(self.durations)
        usd = self.usd if self.priced else None
        rate = pricing.usd_to_cny if pricing is not None else None
        def distribution(values):
            return [{'value': value, 'count': count} for value, count in values.most_common()]
        return {
            'terminal_events': total, 'outcomes': self.outcomes,
            'outcome_rates': {key: count / total if total else None for key, count in self.outcomes.items()},
            'duration_ms': {'count': n, 'p50': self.durations[(50 * n - 1) // 100] if n else None,
                            'p95': self.durations[(95 * n - 1) // 100] if n else None},
            'usage_events': self.usage_count,
            'tokens': {key: count if self.reported[key] else None for key, count in self.tokens.items()},
            'token_reporting': self.reported,
            'providers': distribution(self.providers), 'models': distribution(self.models),
            'agent_runtimes': distribution(self.runtimes),
            'cost': {'priced_usage_events': self.priced, 'unpriced_usage_events': self.usage_count - self.priced,
                     'usd': format(usd, 'f') if usd is not None else None,
                     'cny': format(usd * rate, 'f') if usd is not None and rate is not None else None},
            'rework_count': self.rework, 'wasted_tool_calls': self.wasted,
            'cache_hit_rate': self.cache_read / self.cache_input if self.cache_input else None,
            'process_coverage': {
                'checkout_events': self.checkouts, 'known_checkout_actions': self.checkout_actions,
                'tool_finishes': self.tool_finishes, 'known_tool_outcomes': self.tool_outcomes,
                'cache_usage_events': self.cache_rows, 'cache_input_tokens': self.cache_input,
            },
            'manual_outcomes': self.feedback,
        }


def summarize(events, *, outcome_kind, group_by=(), pricing=None, resolve_payload=None):
    """One outcome denominator per requested terminal event kind; gaps are visible."""
    group_by = tuple(group_by)
    if not outcome_kind or set(group_by) - set(INDEX_DIMENSIONS) or len(set(group_by)) != len(group_by):
        raise ValueError('a terminal event kind and unique supported group dimensions are required')
    total = _Rollup()
    groups = {}
    visible_groups = {}
    for event in events:
        action = checkout_action(event, resolve_payload)
        total.add(event, outcome_kind, pricing, action)
        if group_by and ((event['kind'] == outcome_kind and event.get('outcome') in OUTCOMES) or
                         (event['kind'] in ('llm.usage', 'tool.finished') and event['track'] == 'agent') or
                         (event['kind'] in ('task.checkout', ANNOTATION) and event['track'] == 'evolis')):
            key = tuple(event.get(name) for name in group_by)
            if key not in groups:
                groups[key] = _Rollup()
            groups[key].add(event, outcome_kind, pricing, action)
            if ((event['kind'] == outcome_kind and event.get('outcome') in OUTCOMES) or
                    (event['kind'] == 'llm.usage' and event['track'] == 'agent') or action == 'revise' or
                    (event['kind'] == 'tool.finished' and event['track'] == 'agent' and
                     event.get('outcome') in WASTED_OUTCOMES) or
                    (event['kind'] == ANNOTATION and event['track'] == 'evolis')):
                visible_groups[key] = groups[key]
    return {**total.result(pricing), 'outcome_kind': outcome_kind,
            'groups': [{'dimensions': dict(zip(group_by, key)), **value.result(pricing)}
                       for key, value in visible_groups.items()]}
