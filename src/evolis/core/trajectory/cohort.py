"""Run-level RSI cohorts; compare observed exposure, not causal attribution."""

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import TypedDict

from .cohort_sources import Observation, UsagePricing, observations
from .trajectory import TOKEN_FIELDS

__all__ = ['CohortQuery', 'CohortReport', 'cohort_report']

_Metrics = dict[str, int | float | str | None]
_REFERENCE = {'friction_rate': 0.737, 'friction_density': 1.97}


class _Group(TypedDict):
    workflow: str
    fingerprint: str | None
    metrics: _Metrics
    delta_vs_v03: _Metrics


class _Comparison(TypedDict):
    workflow: str
    baseline: str
    candidate: str
    delta: _Metrics


class CohortReport(TypedDict):
    schema: str
    group_by: str
    asset: str | None
    unmatched_runs: int
    v03_reference: dict[str, float]
    cohorts: list[_Group]
    comparison: _Comparison | None


@dataclass(frozen=True)
class CohortQuery:
    workflow: str | None = None
    group_by: str = 'task_guide_fp'
    asset: str = 'workflow'
    baseline: str | None = None
    candidate: str | None = None

    def __post_init__(self) -> None:
        if self.group_by not in {'task_guide_fp', 'asset_fp', 'model', 'runtime'}:
            raise ValueError('Unknown cohort dimension')
        if not self.asset.strip() or (self.asset != 'workflow' and self.group_by != 'asset_fp'):
            raise ValueError('Choose an asset key only for asset_fp')
        comparing = self.baseline is not None or self.candidate is not None
        if comparing and (not self.workflow or not self.baseline or not self.candidate
                          or self.baseline == self.candidate):
            raise ValueError('Comparison needs one workflow and two different cohort fingerprints')

    @property
    def key(self) -> str:
        return {'task_guide_fp': 'guide', 'asset_fp': self.asset}.get(self.group_by, self.group_by)


def _metrics(rows: list[Observation]) -> _Metrics:
    n = len(rows)
    durations = [r.duration_ms for r in rows if r.duration_ms is not None]
    priced = sum(r.priced for r in rows)
    usage = sum(r.usage for r in rows)
    complete = all(r.usage for r in rows)
    cost = sum((r.usd for r in rows), Decimal(0)) if complete and priced == usage else None
    friction_rate = sum(r.friction > 0 for r in rows) / n
    density = sum(r.friction for r in rows) / n
    result: _Metrics = {
        'runs': n,
        'success_rate': sum(r.completed for r in rows) / n,
        'friction_free_first_pass_rate': sum(r.completed and not r.friction and not r.revised for r in rows) / n,
        'friction_rate': friction_rate,
        'friction_density': density,
        'rework_rate': sum(r.revised for r in rows) / n,
        'human_decisions': sum(r.decisions for r in rows),
        'requirement_snapshots': sum(r.requirement for r in rows),
        'duration_samples': len(durations),
        'mean_duration_ms': sum(durations) / len(durations) if durations else None,
        'usage_events': usage,
        'priced_events': priced,
        'cost_usd': format(cost, 'f') if cost is not None else None,
        'mean_cost_usd': format(cost / n, 'f') if cost is not None else None,
    }
    for field in TOKEN_FIELDS:
        counts = [value for r in rows if (value := r.tokens[field]) is not None]
        total = sum(counts) if complete and len(counts) == n else None
        result[field] = total
        result[f'mean_{field}'] = total / n if total is not None else None
    return result


def _delta(before: _Metrics, after: _Metrics) -> _Metrics:
    result: _Metrics = {}
    for key, left in before.items():
        right = after[key]
        if isinstance(left, str) and isinstance(right, str):
            result[key] = format(Decimal(right) - Decimal(left), 'f')
        elif isinstance(left, (int, float)) and isinstance(right, (int, float)):
            result[key] = right - left
        else:
            result[key] = None
    return result


def cohort_report(root: Path, query: CohortQuery | None = None, *,
                  pricing: UsagePricing | None = None) -> CohortReport:
    """Group whole Runs once per distinct exposure within a stable workflow ID.

    Groups may overlap. Missing labels form a separate null bucket. Compare
    full fingerprints from this report; never match prefixes or cross workflows.
    Cost and each token bucket require complete coverage. Reasoning is part
    of output, not another billable category. Duration covers terminal Runs.
    """
    query = query or CohortQuery()
    groups: dict[tuple[str, str | None], list[Observation]] = defaultdict(list)
    skipped = 0
    for row in observations(root, pricing):
        if not row.workflow:
            skipped += 1
        elif query.workflow is None or row.workflow == query.workflow:
            for fp in row.labels.get(query.key) or (None,):
                groups[row.workflow, fp].append(row)
    metrics = {k: _metrics(groups[k]) for k in sorted(groups, key=lambda k: (k[0], k[1] or ''))}
    comparison: _Comparison | None = None
    if query.workflow and query.baseline and query.candidate:
        left = metrics.get((query.workflow, query.baseline))
        right = metrics.get((query.workflow, query.candidate))
        if left is None or right is None:
            raise ValueError('No matching cohort in this workflow')
        comparison = {'workflow': query.workflow, 'baseline': query.baseline, 'candidate': query.candidate,
                      'delta': _delta(left, right)}
    return {
        'schema': 'evolis.trajectory.cohort/v1', 'group_by': query.group_by,
        'asset': query.asset if query.group_by == 'asset_fp' else None,
        'unmatched_runs': skipped, 'v03_reference': _REFERENCE.copy(),
        'cohorts': [{'workflow': workflow, 'fingerprint': fp, 'metrics': values,
                     'delta_vs_v03': _delta(dict(_REFERENCE), values)} for (workflow, fp), values in metrics.items()],
        'comparison': comparison,
    }
