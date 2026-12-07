"""Count committed automation reservations independently of apparent progress."""

from typing import Any

__all__ = ['continuation_budget_exhausted']


def continuation_budget_exhausted(
    decisions: list[dict[str, Any]], candidate: dict[str, Any], *, limit: int,
) -> bool:
    """Return whether issuing another offer would exceed this execution scope's budget.

    Count reservations, not delivery acknowledgements: a transport error may
    conceal consumption. A progress fingerprint, repeat question, or different
    action does not replenish this budget; a new claim/binding/stop fence does.
    The caller must CAS the offer against the same snapshot used here.
    """
    if type(limit) is not int or limit < 0:
        raise ValueError('Continuation budget must be a non-negative integer.')
    keys = ('task_name', 'binding_id', 'claim_id', 'stop_revision')
    scope = tuple(candidate.get(key) for key in keys)
    used: set[str] = set()
    for row in decisions:
        if row['kind'] != 'continuation_offer':
            continue
        prior = row['candidate']
        if tuple(prior.get(key) for key in keys) == scope:
            used.add(row['delivery_id'])
    return len(used) >= limit
