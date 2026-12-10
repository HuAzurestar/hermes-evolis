"""Start probe, bounded polling, failure classification and durable completion."""

from collections.abc import Callable, Mapping
from dataclasses import replace
from time import time
from types import MappingProxyType

from .model import START_PROBE_SECONDS, AwaitObserver, AwaitReadback, AwaitSpec, Observation, Outcome
from .store import AwaitState, AwaitStore

__all__ = ['AwaitEngine', 'register_await_observers']


def register_await_observers(
    registry: dict[str, AwaitObserver], observers: Mapping[str, AwaitObserver],
) -> None:
    """Composition entry point. Neither loads providers nor replaces registered kinds."""
    if any(not kind.strip() or kind in registry for kind in observers):
        raise ValueError('Empty or duplicate await observer kind.')
    registry.update(observers)


class AwaitEngine:
    def __init__(self, store: AwaitStore, observers: Mapping[str, AwaitObserver], *,
                 clock: Callable[[], float] = time, poll_interval: float = 2) -> None:
        if not 0 < poll_interval <= START_PROBE_SECONDS:
            raise ValueError('Invalid await poll interval.')
        self.store = store
        self.observers = dict(observers)
        self.clock = clock
        self.poll_interval = poll_interval

    def trigger(self, spec: AwaitSpec) -> AwaitState:
        """Persist before provider I/O. Repeating the same trigger reuses the original wait."""
        if spec.kind not in self.observers:
            raise ValueError(f'Unregistered await kind: {spec.kind}')
        now = self.clock()
        self.store.create(AwaitState(spec, now, now))
        return self.poll(spec.await_id)

    def poll(self, await_id: str) -> AwaitState:
        state = self.store.read(await_id)
        now = self.clock()
        if state.readback is not None or now < state.due_at:
            return state
        deadline = state.started_at + state.spec.timeout
        startup = min(deadline, state.started_at + START_PROBE_SECONDS)
        limit = startup if not state.started else deadline
        nxt = replace(state, revision=state.revision + 1)
        if now >= limit:
            return self.store.commit(self._expired(nxt))
        obs = self.observers[state.spec.kind].observe(MappingProxyType(state.spec.target), budget=min(15, limit - now))
        ended = self.clock()
        return self.store.commit(self._advance(nxt, obs, ended, limit, deadline))

    def _advance(self, state: AwaitState, obs: Observation, now: float, limit: float, deadline: float) -> AwaitState:
        if obs.status == 'passed':
            return _finish(state, 'passed', obs, 'completed')
        if obs.status == 'mid_failed':
            return _finish(state, 'failed', obs, 'external_failure')
        if obs.status == 'draft':
            return _finish(state, 'failed', obs, 'ci_not_triggered')
        if obs.status in ('retryable', 'rate_limited'):
            return self._retry(state, obs, now, limit)
        state = replace(state, started=state.started or obs.status == 'running', errors=())
        limit = deadline if state.started else limit
        if now >= limit:
            return self._expired(state)
        return replace(state, due_at=min(limit, now + self.poll_interval))

    def _retry(self, state: AwaitState, obs: Observation, now: float, limit: float) -> AwaitState:
        errors = (*state.errors, {**obs.facts, 'cause': obs.cause, 'status': obs.status,
                                 'summary': obs.evidence_summary})
        state = replace(state, errors=errors)
        policy = state.spec.retry_policy
        if len(errors) >= min(policy.max_retries + 1, state.spec.circuit_policy.failure_threshold) or now >= limit:
            return _finish(state, 'degraded', obs, 'provider_unavailable')
        delay = min(policy.max_delay, policy.initial_delay * 2 ** (len(errors) - 1))
        return replace(state, due_at=min(limit, now + delay))

    def _expired(self, state: AwaitState) -> AwaitState:
        if state.errors:
            last = state.errors[-1]
            return _finish(state, 'degraded', Observation('retryable', last['cause'], last['summary'],
                           suggested_action='Check provider availability before retrying.'), 'provider_unavailable')
        if not state.started:
            cause = 'ci_not_triggered' if state.spec.kind == 'github_ci' else 'not_started'
            obs = Observation('not_started', cause, 'No start observed before probe deadline.',
                              suggested_action='Check trigger and exact target before retrying.')
            return _finish(state, 'failed', obs, cause)
        return _finish(state, 'failed', Observation('running', 'await_timeout', 'No terminal result before deadline.',
                       suggested_action='Check the external operation.'), 'await_timeout')


def _finish(state: AwaitState, outcome: Outcome, obs: Observation, fallback: str) -> AwaitState:
    readback = AwaitReadback(outcome, obs.cause or fallback, obs.evidence_summary, obs.logs_ref,
                             obs.suggested_action, state.errors if outcome == 'degraded' else ())
    return replace(state, readback=readback)
