"""Values crossing the observer, durable wait, and wake-consumer boundaries."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from math import isfinite
from typing import Literal, Protocol

__all__ = ['START_PROBE_SECONDS', 'AwaitObserver', 'AwaitReadback', 'AwaitSpec', 'CircuitPolicy',
           'Observation', 'Outcome', 'RetryPolicy']

Outcome = Literal['passed', 'failed', 'degraded']
Status = Literal['draft', 'not_started', 'running', 'passed', 'mid_failed', 'retryable', 'rate_limited']
START_PROBE_SECONDS = 60
MAX_RETRIES = 10
MAX_BACKOFF_SECONDS = 60


@dataclass(frozen=True)
class RetryPolicy:
    max_retries: int = 3
    initial_delay: float = 1
    max_delay: float = 15

    def __post_init__(self) -> None:
        valid_delay = 0 < self.initial_delay <= self.max_delay <= MAX_BACKOFF_SECONDS
        if not 0 <= self.max_retries <= MAX_RETRIES or not valid_delay:
            raise ValueError('Invalid await retry policy.')


@dataclass(frozen=True)
class CircuitPolicy:
    # Initial failure plus three retry failures opens the default circuit.
    failure_threshold: int = 4

    def __post_init__(self) -> None:
        if not 0 < self.failure_threshold <= MAX_RETRIES + 1:
            raise ValueError('Invalid await circuit threshold.')


@dataclass(frozen=True)
class AwaitSpec:
    await_id: str
    kind: str
    target: dict[str, str]
    timeout: float
    retry_policy: RetryPolicy = field(default_factory=RetryPolicy)
    circuit_policy: CircuitPolicy = field(default_factory=CircuitPolicy)
    # Opaque host routing identity. It is never sourced from a provider response.
    scope: dict[str, str] = field(default_factory=dict[str, str])

    def __post_init__(self) -> None:
        if not (self.await_id.strip() and self.kind.strip() and isfinite(self.timeout) and self.timeout > 0):
            raise ValueError('Await requires an ID, kind, and finite positive timeout.')


@dataclass(frozen=True)
class AwaitReadback:
    outcome: Outcome
    cause: str
    evidence_summary: str
    logs_ref: str | None
    suggested_action: str
    # Snapshots from the consecutive failures that tripped the breaker, in order.
    errors: tuple[dict[str, str], ...] = ()
    identity: dict[str, str] = field(default_factory=dict[str, str])


@dataclass(frozen=True)
class Observation:
    status: Status
    cause: str = ''
    evidence_summary: str = ''
    logs_ref: str | None = None
    suggested_action: str = ''
    facts: dict[str, str] = field(default_factory=dict[str, str])
    # An observer may discover an exact provider ID on its first successful read.
    # These values are write-once and never replace fields in the original target.
    identity: dict[str, str] = field(default_factory=dict[str, str])


class AwaitObserver(Protocol):
    def observe(self, target: Mapping[str, str], *, budget: float) -> Observation:
        """Read the exact target, including on first poll; bound I/O by budget in seconds."""
        ...
