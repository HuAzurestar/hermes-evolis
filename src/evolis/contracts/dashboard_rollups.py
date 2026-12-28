"""Wire projections for the indexed Dashboard views."""
from datetime import date
from typing import Annotated, Literal

from pydantic import AwareDatetime, Field

from .dashboard_mutations import Count, NonEmpty, RunId, WireModel

__all__ = ['ControlState', 'DailyInsights', 'HotspotRuns', 'RollupDimension', 'RunActivity', 'RunLite', 'RunLitePage',
           'RunRevisionRef', 'RunWakeStatus', 'TaskState', 'TurnLease', 'DAILY_MEDIA', 'HOTSPOT_MEDIA',
           'RUN_LITE_MEDIA', 'rollup_parameters', 'with_rollup_responses']

TaskState = Literal['C', 'P', 'R', 'Q', 'B', 'E', 'F', 'S']
ControlState = Literal['active', 'paused', 'logged_out', 'session_ended', 'reconnect_required',
                       'completed', 'cancelled', 'failed']
RunActivity = Literal['active', 'awaiting_human', 'stalled', 'pending_wake', 'inactive']
RUN_LITE_MEDIA = 'application/vnd.evolis.run-lite+json'
DAILY_MEDIA = 'application/vnd.evolis.daily-insights+json'
HOTSPOT_MEDIA = 'application/vnd.evolis.hotspot-runs+json'

RollupDimension = Literal['workflow', 'repository', 'model', 'agent_runtime', 'task']
Amount = Annotated[float, Field(ge=0)]


class TurnLease(WireModel):
    expires_at: AwareDatetime


class RunWakeStatus(WireModel):
    state: Literal['pending', 'scheduled', 'backoff', 'rejected', 'consumed']
    reason: Annotated[str, Field(max_length=64)] | None = None
    retry_at: AwareDatetime | None = None
    backoff_seconds: Annotated[int, Field(gt=0, le=86400)] | None = None


class RunLite(WireModel):
    run_id: RunId
    workflow_id: NonEmpty
    revision: Count
    state: TaskState
    control_state: ControlState
    activity: RunActivity
    current_task: NonEmpty | None
    created_at: AwareDatetime | None
    updated_at: AwareDatetime | None
    answerable: bool
    waiting_since: AwareDatetime | None
    status_label: NonEmpty | None
    turn_lease: TurnLease | None = Field(description='Current verified Hermes session lease, if known.')


class RunLitePage(WireModel):
    items: list[RunLite]
    next_cursor: NonEmpty | None
    total: Count
    active: Count
    awaiting_human: Count
    answerable_count: Count = Field(default=0, description='Answerable Runs across all matching pages at query time.')
    complete: bool = Field(description='False while the background index is catching up.')


class RollupMetrics(WireModel):
    runs_started: Count
    runs_completed: Count
    runs_failed: Count
    runs_cancelled: Count
    events: Count
    errors: Count
    error_classes: dict[str, Count]
    friction_codes: dict[str, Count]
    checkouts: Count
    reworks: Count
    duration_samples: Count
    duration_ms: Count | None
    run_duration_samples: Count
    run_duration_ms: Count | None
    human_wait_samples: Count
    human_wait_ms: Count | None
    usage_samples: Count
    input_tokens: Count | None
    output_tokens: Count | None
    cache_read_tokens: Count | None
    cache_write_tokens: Count | None
    reasoning_tokens: Count | None
    cost_samples: Count
    cost_usd: Amount | None = Field(description='Sum of recorded costs and available configured estimates.')
    cost_cny: Amount | None


class DailyBucket(WireModel):
    day: date
    workflow: NonEmpty
    evolis_version: NonEmpty | None = Field(description='Recorded Evolis package version; null for legacy unknowns.')
    key: NonEmpty | None
    metrics: RollupMetrics


class Hotspot(WireModel):
    repository: NonEmpty | None
    workflow: NonEmpty
    task: NonEmpty | None
    subtype: NonEmpty
    count: Count


class DailyInsights(WireModel):
    since: date
    until: date
    dimension: RollupDimension
    complete: bool
    totals: RollupMetrics
    days: list[DailyBucket]
    hotspots: list[Hotspot]


class RunRevisionRef(WireModel):
    run_id: RunId
    revision: Count


class HotspotRuns(WireModel):
    since: date
    until: date
    complete: bool
    items: list[RunRevisionRef]
    next_cursor: NonEmpty | None


def rollup_parameters(parameter):
    return [
        parameter('view', Literal['rollups', 'hotspot'], description='Indexed response projection.'),
        parameter('window', Literal['7d', '30d', '90d'], description='UTC daily rollup window.'),
        parameter('dim', RollupDimension, description='Break down by dimension.'),
        *[parameter(name, NonEmpty, description=text) for name, text in (
            ('workflow_id', 'Filter by workflow.'), ('evolis_version', 'Filter by recorded Evolis package version.'),
            ('repository', 'Hotspot repository.'), ('task', 'Hotspot task.'), ('subtype', 'Hotspot subtype.'))],
    ]


def with_rollup_responses(paths, schema):
    for path, media, model in (('/runs', RUN_LITE_MEDIA, RunLitePage), ('/insights', DAILY_MEDIA, DailyInsights),
                               ('/insights', HOTSPOT_MEDIA, HotspotRuns)):
        response = paths['/api/v1/profiles/{profile}' + path]['get']['responses']['200']
        response['content'][media] = {'schema': schema(model)}
    return paths
