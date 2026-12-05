"""Offline KPIs over a caller-selected, visible set of Runs and observations."""

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal

from evolis.ports.trajectory import ErrorClass, FrictionCode, TrajectoryEvent

__all__ = ['EventTotals', 'HealthMetrics', 'RunStatisticsInput', 'Statistics', 'StatisticsBreakdown',
           'summarize_statistics']

_Dimension = Literal['workflow', 'model', 'agent_runtime']


def _check_counts(numerator: int | None, denominator: int | None) -> None:
    if (numerator is not None and numerator < 0) or (denominator is not None and denominator < 0):
        raise ValueError('Waste and total measurements must be nonnegative.')
    if numerator is not None and denominator is not None and numerator > denominator:
        raise ValueError('Waste cannot exceed the total measurement.')


@dataclass(frozen=True)
class RunStatisticsInput:
    """One Run's explicitly observed status, attribution and coverage.

    ``completed`` means state S; None means the state is not known. Set
    ``friction_complete`` only when the supplied observations cover this Run
    in the selected scope. Turn counts and wait/Run durations refer to the
    same scope; durations must exclude overlapping wait time counted twice.
    """

    run_id: str
    workflow: str | None = None
    model: str | None = None
    agent_runtime: str | None = None
    completed: bool | None = None
    friction_complete: bool = False
    wasted_turns: int | None = None
    total_turns: int | None = None
    human_wait_ms: int | None = None
    total_run_ms: int | None = None

    def __post_init__(self) -> None:
        _check_counts(self.wasted_turns, self.total_turns)
        _check_counts(self.human_wait_ms, self.total_run_ms)


@dataclass(frozen=True)
class HealthMetrics:
    runs_observed: int
    completion_rate: float | None
    friction_free_first_pass_rate: float | None
    friction_density: float | None
    waste_rate: float | None  # Wasted turns / total turns (the Dashboard v1 scalar).
    human_wait_rate: float | None  # Human-wait time / total Run time, a separate unit.
    silent_false_run_count: int  # Distinct Runs with observed F7, not inferred status.
    error_classes: dict[ErrorClass, int]
    friction_codes: dict[FrictionCode, int]


@dataclass(frozen=True)
class StatisticsBreakdown:
    dimension: _Dimension
    value: str
    metrics: HealthMetrics


@dataclass(frozen=True)
class EventTotals:
    """Observed costs and errors by event identity, not Run experiment labels."""

    dimension: _Dimension
    value: str
    known_cost_usd: Decimal | None
    priced_events: int
    unpriced_usage_events: int
    error_classes: dict[ErrorClass, int]


@dataclass(frozen=True)
class Statistics:
    overall: HealthMetrics
    breakdowns: tuple[StatisticsBreakdown, ...]
    event_totals: tuple[EventTotals, ...]


@dataclass
class _Observations:
    errors: Counter[ErrorClass] = field(default_factory=Counter[ErrorClass])
    friction: Counter[FrictionCode] = field(default_factory=Counter[FrictionCode])

    def add(self, event: TrajectoryEvent) -> None:
        if event.error_class is not None:
            self.errors[event.error_class] += 1
        if event.event_type == 'friction_detected' and event.friction_code is not None:
            self.friction[event.friction_code] += 1


def _first_pass(run: RunStatisticsInput, observed: _Observations) -> bool | None:
    if run.completed is False or observed.friction:
        return False
    return run.completed if run.friction_complete else None


@dataclass
class _Ratio:
    numerator: int = 0
    denominator: int = 0
    complete: bool = True

    def add(self, numerator: int | None, denominator: int | None) -> None:
        if numerator is None or denominator is None:
            self.complete = False
        else:
            self.numerator += numerator
            self.denominator += denominator

    def result(self) -> float | None:
        return self.numerator / self.denominator if self.complete and self.denominator else None


@dataclass
class _Rollup:
    runs: int = 0
    false_runs: int = 0
    completion: _Ratio = field(default_factory=_Ratio)
    first_pass: _Ratio = field(default_factory=_Ratio)
    density: _Ratio = field(default_factory=_Ratio)
    waste: _Ratio = field(default_factory=_Ratio)
    wait: _Ratio = field(default_factory=_Ratio)
    errors: Counter[ErrorClass] = field(default_factory=Counter[ErrorClass])
    friction: Counter[FrictionCode] = field(default_factory=Counter[FrictionCode])

    def add(self, run: RunStatisticsInput, observed: _Observations) -> None:
        self.runs += 1
        self.false_runs += 'F7' in observed.friction
        self.completion.add(run.completed, 1)
        self.first_pass.add(_first_pass(run, observed), 1)
        self.density.add(sum(observed.friction.values()) if run.friction_complete else None, 1)
        self.waste.add(run.wasted_turns, run.total_turns)
        self.wait.add(run.human_wait_ms, run.total_run_ms)
        self.errors.update(observed.errors)
        self.friction.update(observed.friction)

    def result(self) -> HealthMetrics:
        return HealthMetrics(
            runs_observed=self.runs, completion_rate=self.completion.result(),
            friction_free_first_pass_rate=self.first_pass.result(), friction_density=self.density.result(),
            waste_rate=self.waste.result(), human_wait_rate=self.wait.result(),
            silent_false_run_count=self.false_runs, error_classes=dict(sorted(self.errors.items())),
            friction_codes=dict(sorted(self.friction.items())),
        )


def _dimensions(run: RunStatisticsInput) -> tuple[tuple[_Dimension, str | None], ...]:
    return ('workflow', run.workflow), ('model', run.model), ('agent_runtime', run.agent_runtime)


@dataclass
class _EventTotals:
    usd: Decimal = Decimal(0)
    priced: int = 0
    unpriced: int = 0
    errors: Counter[ErrorClass] = field(default_factory=Counter[ErrorClass])

    def add(self, event: TrajectoryEvent) -> None:
        if event.cost is not None:
            self.usd += Decimal(str(event.cost.usd))
            self.priced += 1
        elif event.tokens is not None:
            self.unpriced += 1
        if event.error_class is not None:
            self.errors[event.error_class] += 1

    def result(self, dimension: _Dimension, value: str) -> EventTotals:
        return EventTotals(dimension, value, self.usd if self.priced else None,
                           self.priced, self.unpriced, dict(sorted(self.errors.items())))


def _event_dimensions(run: RunStatisticsInput, event: TrajectoryEvent) -> tuple[tuple[_Dimension, str | None], ...]:
    return ('workflow', run.workflow), ('model', event.model_id), ('agent_runtime', event.host_runtime)


def _collect_observations(
    selected: dict[str, RunStatisticsInput], events: Iterable[TrajectoryEvent],
) -> tuple[dict[str, _Observations], tuple[EventTotals, ...]]:
    observed = {run_id: _Observations() for run_id in selected}
    totals: dict[tuple[_Dimension, str], _EventTotals] = {}
    for event in events:
        run = selected.get(event.run_id)
        if run is None:
            continue
        observed[event.run_id].add(event)
        for dimension, value in _event_dimensions(run, event):
            if value is not None:
                key = dimension, value
                if key not in totals:
                    totals[key] = _EventTotals()
                totals[key].add(event)
    return observed, tuple(total.result(*key) for key, total in sorted(totals.items()))


def summarize_statistics(runs: Iterable[RunStatisticsInput], events: Iterable[TrajectoryEvent]) -> Statistics:
    """Group by each Run's declared workflow, model and runtime independently.

    Only observations for selected Runs contribute. Missing attribution omits a
    breakdown, not the Run. Ratios use all selected Runs in their bucket and
    return None if required evidence is missing or the denominator is zero.
    Completion counts state S; first pass counts state S without friction;
    density is detections per Run. Waste and wait use weighted totals.
    Detection and error counts reflect observed rows, even with partial coverage.
    Event totals use the actual model and runtime, which can differ from a Run's
    experiment labels. Known costs are a subtotal, never a fill for missing cost.
    """
    selected: dict[str, RunStatisticsInput] = {}
    for run in runs:
        if run.run_id in selected:
            raise ValueError('Each selected Run must appear exactly once.')
        selected[run.run_id] = run
    observed, event_totals = _collect_observations(selected, events)
    overall = _Rollup()
    groups: dict[tuple[_Dimension, str], _Rollup] = {}
    for run_id, run in selected.items():
        overall.add(run, observed[run_id])
        for dimension, value in _dimensions(run):
            if value is not None:
                key = dimension, value
                if key not in groups:
                    groups[key] = _Rollup()
                groups[key].add(run, observed[run_id])
    return Statistics(overall.result(), tuple(
        StatisticsBreakdown(dimension, value, rollup.result())
        for (dimension, value), rollup in sorted(groups.items())
    ), event_totals)
