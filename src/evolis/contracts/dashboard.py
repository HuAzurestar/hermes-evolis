"""Dashboard v1 wire DTOs and offline OpenAPI generation (no HTTP router)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import (AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter,
                      field_validator, model_validator)

from evolis.ports.trajectory import ErrorClass, FrictionCode

__all__ = [
    'ActionReceipt', 'Approval', 'ApprovalAnswer', 'ConfigIssue', 'DaemonStatus', 'Error',
    'ErrorClassCount', 'FrictionCount', 'FrictionHotspot', 'HealthBreakdown', 'HealthInsights',
    'HealthMetrics', 'InputAnswer', 'InputRequest', 'InteractionAnswer', 'Invalidation',
    'NewRelease', 'PendingInteraction', 'PortStatus', 'QueuedDelegation', 'ReleaseNotice', 'RestartReceipt',
    'RestartRequest', 'RunActivity', 'RunDetail', 'RunPage', 'RunRevisionRef', 'RunSummary', 'SubprocessStatus',
    'SystemPanel', 'TrajectoryEventPage', 'TrajectoryTreePage', 'WireModel', 'openapi_document',
]

RunId = Annotated[str, StringConstraints(pattern=r'^[0-9a-f]{32}$')]
ProfileName = Annotated[str, StringConstraints(pattern=r'^[a-z0-9][a-z0-9_-]{0,63}$')]
NonEmpty = Annotated[str, StringConstraints(min_length=1)]
Count = Annotated[int, Field(ge=0)]
Limit = Annotated[int, Field(ge=1, le=200)]
Rate = Annotated[float, Field(ge=0, le=1)]
TaskState = Literal['C', 'P', 'R', 'Q', 'B', 'E', 'F', 'S']
RunStatus = Literal['active', 'completed', 'inactive']
RunSort = Literal['active_first', 'created_desc', 'updated_desc']
ControlState = Literal['active', 'paused', 'logged_out', 'session_ended', 'reconnect_required',
                       'completed', 'cancelled', 'failed']
RunActivity = Literal['active', 'awaiting_human', 'stalled', 'pending_wake', 'inactive']
WaitCause = Literal['host_approval_timeout', 'ci_not_triggered', 'work_budget_exhausted']
ServiceHealth = Literal['ok', 'degraded', 'unavailable']


class WireModel(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', allow_inf_nan=False, hide_input_in_errors=True)


class RunSummary(WireModel):
    run_id: RunId
    workflow_id: NonEmpty
    revision: Count
    state: TaskState
    control_state: ControlState
    activity: RunActivity = Field(description='Observed activity, distinct from persisted control state.')
    current_task: NonEmpty | None
    created_at: AwareDatetime | None
    updated_at: AwareDatetime | None

    @model_validator(mode='after')
    def check_activity(self):
        if self.activity == 'active' and self.control_state != 'active':
            raise ValueError('Only an active control state can have active activity.')
        return self


class RunPage(WireModel):
    items: list[RunSummary]
    next_cursor: NonEmpty | None


class InputQuestion(WireModel):
    question: NonEmpty
    kind: Literal['single_select', 'multi_select', 'text_input']
    choices: list[NonEmpty]
    allow_other: bool
    required: bool


class Approval(WireModel):
    kind: Literal['approval']
    interaction_id: NonEmpty
    claim_id: NonEmpty
    task_name: NonEmpty
    reason: NonEmpty
    expires_at: AwareDatetime | None


class InputRequest(WireModel):
    kind: Literal['input']
    interaction_id: NonEmpty
    claim_id: NonEmpty
    task_name: NonEmpty
    reason: NonEmpty
    questions: list[InputQuestion]


PendingInteraction = Annotated[Approval | InputRequest, Field(discriminator='kind')]


class QueuedDelegation(WireModel):
    target: NonEmpty = Field(description='Safe delegation target label, never an address or command.')
    issue_url: Annotated[str, StringConstraints(pattern=r'^https://[^\s?#]+$')] | None = Field(
        description='Visible canonical HTTPS Multica issue URL for a configured origin; otherwise null.')
    wait_duration_ms: Count
    retry_count: Count

    @field_validator('issue_url')
    @classmethod
    def check_issue_url(cls, value):
        if value is not None:
            try:
                url = urlsplit(value)
                valid = (url.hostname and url.username is None and url.password is None
                         and '\\' not in value and not any(ord(char) < 32 or ord(char) == 127 for char in value)
                         and '/issues/' in url.path and url.path.rsplit('/issues/', 1)[1].strip('/'))
            except ValueError:
                valid = False
            if not valid:
                raise ValueError('Expected a safe Multica issue URL.')
        return value


class RunDetail(RunSummary):
    task_states: dict[str, TaskState]
    pending_interaction: PendingInteraction | None
    queued_delegation: QueuedDelegation | None
    wait_cause: WaitCause | None

    @model_validator(mode='after')
    def check_delegation_state(self):
        if self.queued_delegation is not None and self.state != 'Q':
            raise ValueError('Queued delegation requires Task state Q.')
        return self


class ApprovalAnswer(WireModel):
    kind: Literal['approval']
    expected_revision: Count
    claim_id: NonEmpty
    decision: Literal['approve', 'decline']


class InputAnswer(WireModel):
    kind: Literal['input']
    expected_revision: Count
    claim_id: NonEmpty
    answers: dict[Annotated[str, StringConstraints(pattern=r'^(0|[1-9][0-9]*)$')], list[str]] = Field(
        description='Zero-based question indices as string keys; one value for text or single-select answers.')


InteractionAnswer = Annotated[ApprovalAnswer | InputAnswer, Field(discriminator='kind')]


class ActionReceipt(WireModel):
    run_id: RunId
    revision: Count
    interaction_id: NonEmpty


class TrajectoryNode(WireModel):
    node_id: NonEmpty
    parent_id: NonEmpty | None
    task_name: NonEmpty | None
    label: NonEmpty
    narration: str | None = Field(description='Redacted display text, never original prompt or tool payload.')
    occurred_at: AwareDatetime


class TrajectoryTreePage(WireModel):
    items: list[TrajectoryNode]
    next_cursor: NonEmpty | None


class TrajectoryEvent(WireModel):
    event_id: NonEmpty
    node_id: NonEmpty | None
    task_name: NonEmpty | None
    track: NonEmpty
    kind: NonEmpty
    occurred_at: AwareDatetime
    outcome: str | None
    summary: str | None = Field(description='Redacted event summary. No original payload or payload reference.')


class TrajectoryEventPage(WireModel):
    items: list[TrajectoryEvent]
    next_cursor: NonEmpty | None


class HealthMetrics(WireModel):
    runs_observed: Count
    completion_rate: Rate | None
    friction_free_first_pass_rate: Rate | None
    friction_density: Annotated[float, Field(ge=0)] | None
    waste_rate: Rate | None
    silent_false_run_count: Count


class HealthBreakdown(WireModel):
    dimension: Literal['workflow', 'model', 'agent_runtime']
    key: NonEmpty = Field(description='Safe grouping label; no account, host, or session identifiers.')
    metrics: HealthMetrics


class ErrorClassCount(WireModel):
    error_class: ErrorClass
    count: Count


class FrictionCount(WireModel):
    friction_code: FrictionCode
    count: Count


class RunRevisionRef(WireModel):
    run_id: RunId
    revision: Count


class FrictionHotspot(WireModel):
    repository: NonEmpty = Field(description='Safe repository label, not a URL or local path.')
    workflow: NonEmpty
    task: NonEmpty | None
    subtype: NonEmpty
    count: Count
    drilldown: list[RunRevisionRef]


class HealthInsights(HealthMetrics):
    breakdowns: list[HealthBreakdown]
    error_classes: list[ErrorClassCount]
    friction_codes: list[FrictionCount]
    hotspots: list[FrictionHotspot]


class DaemonStatus(WireModel):
    state: Literal['running', 'stopped', 'starting', 'unavailable']
    version: NonEmpty | None


class SubprocessStatus(WireModel):
    component: Literal['daemon', 'dashboard', 'adapter']
    state: Literal['running', 'stopped', 'starting', 'failed', 'unknown']
    version: NonEmpty | None


class PortStatus(WireModel):
    component: Literal['dashboard', 'preview']
    port: Annotated[int, Field(ge=1, le=65535)]


class ConfigIssue(WireModel):
    component: Literal['daemon', 'dashboard', 'adapter']
    code: Literal['invalid_config', 'unsupported_config', 'port_unavailable']


class SystemPanel(WireModel):
    profile: ProfileName
    version: NonEmpty
    access_mode: Literal['local_operator', 'read_only_preview']
    health: ServiceHealth
    daemon: DaemonStatus | None
    subprocesses: list[SubprocessStatus]
    ports: list[PortStatus]
    config_errors: list[ConfigIssue]
    restart_required: bool | None


class NewRelease(WireModel):
    channel: Literal['stable', 'preview']
    version: NonEmpty


class ReleaseNotice(WireModel):
    current_version: NonEmpty
    checking: bool
    update: NewRelease | None


class RestartRequest(WireModel):
    component: Literal['daemon']


class RestartReceipt(WireModel):
    component: Literal['daemon']
    status: Literal['accepted']


class Invalidation(WireModel):
    resource: Literal['runs', 'run', 'trajectory', 'insights', 'system']
    run_id: RunId | None


ErrorCode = Literal['bad_request', 'forbidden', 'not_found', 'conflict', 'payload_too_large',
                    'unsupported_media_type', 'internal_error', 'unavailable']


class Error(WireModel):
    code: ErrorCode
    message: NonEmpty = Field(description='Safe display message; no raw exception, secrets, or local paths.')


ERRORS = {
    '400': ('bad_request', 'Invalid input, query or cursor.'),
    '403': ('forbidden', 'Request is outside the allowed origin, mode or operator scope.'),
    '404': ('not_found', 'Profile or resource not found.'),
    '409': ('conflict', 'Stale Run revision, claim, or interaction; reload before retrying.'),
    '413': ('payload_too_large', 'Request body is too large.'),
    '415': ('unsupported_media_type', 'Expected application/json.'),
    '500': ('internal_error', 'Unexpected server error.'),
    '503': ('unavailable', 'Required local service unavailable.'),
}


def openapi_document() -> dict:
    """Build an OpenAPI 3.1 document from the actual wire types."""
    schemas: dict = {}

    def schema(wire_type):
        result = TypeAdapter(wire_type).json_schema(ref_template='#/components/schemas/{model}')
        for name, definition in result.pop('$defs', {}).items():
            if schemas.setdefault(name, definition) != definition:
                raise ValueError(f'Conflicting Dashboard schema: {name}')
        if isinstance(wire_type, type) and issubclass(wire_type, WireModel):
            if schemas.setdefault(wire_type.__name__, result) != result:
                raise ValueError(f'Conflicting Dashboard schema: {wire_type.__name__}')
            return {'$ref': f'#/components/schemas/{wire_type.__name__}'}
        return result

    def parameter(name, wire_type, *, default=None, location='query', description):
        value_schema = schema(wire_type)
        if default is not None:
            value_schema['default'] = default
        return {'name': name, 'in': location, 'required': location == 'path',
                'schema': value_schema, 'description': description}

    profile = parameter('profile', ProfileName, location='path', description='Profile name (not a filesystem path).')
    run_id = parameter('run_id', RunId, location='path', description='Run identifier.')
    revision = parameter('revision', Count, description='Exact committed Run revision; omit for latest.')
    interaction_id = parameter('interaction_id', NonEmpty, location='path', description='Current interaction identifier.')
    page = [parameter('cursor', NonEmpty, description='Opaque continuation for this Profile, route and filter set.'),
            parameter('limit', Limit, default=50, description='Maximum number of items.')]
    since = parameter('since', AwareDatetime, description='Inclusive start timestamp (RFC 3339).')
    until = parameter('until', AwareDatetime, description='Exclusive end timestamp (RFC 3339).')
    filters = [parameter('status', RunStatus, description='Omit for all statuses.'),
               parameter('sort', RunSort, default='active_first', description='Ordering; Run ID breaks ties.'),
               parameter('state', TaskState, description='Exact current Task state.'),
               parameter('workflow_id', NonEmpty, description='Exact workflow identifier.')]
    prefix = '/api/v1/profiles/{profile}'
    paths: dict = {}
    error_schema = schema(Error)

    def operation(path, operation_id, description, result, parameters=(), *, body=None, stream=False,
                  accepted=False, conflict=None):
        status = {'description': ('Invalidation notifications' if stream else
                                  'Restart accepted, not completed' if accepted else 'Success'), 'content': {}}
        if stream:
            status['content']['text/event-stream'] = {
                'schema': {'type': 'string'}, 'x-event-data-schema': schema(Invalidation),
            }
        else:
            status['content']['application/json'] = {'schema': schema(result)}
        entry = {'operationId': operation_id, 'description': description, 'parameters': [profile, *parameters],
                 'responses': {'202' if accepted else '200': status}}
        for code, (error_code, text) in ERRORS.items():
            if body is None and code in ('409', '413', '415'):
                continue
            entry['responses'][code] = {
                'description': conflict if code == '409' and conflict else text,
                'content': {'application/json': {'schema': {'allOf': [error_schema],
                    'properties': {'code': {'const': error_code}}}}},
            }
        if body is not None:
            entry['requestBody'] = {'required': True, 'content': {'application/json': {'schema': schema(body)}}}
            entry['security'] = [{'DashboardCsrf': []}]
        paths[prefix + path] = {'post' if body is not None else 'get': entry}

    operation('/runs', 'listRuns', 'List committed Runs for this Profile.', RunPage, [*filters, *page])
    operation('/runs/{run_id}', 'getRun', 'Read exact committed Run detail or the latest revision. '
              'Historical revisions never expose actionable interactions.', RunDetail, [run_id, revision])
    operation('/runs/{run_id}/trajectory/tree', 'getTrajectoryTree', 'Read a page of narrated nodes in parent-first order.',
              TrajectoryTreePage, [run_id, *page])
    operation('/runs/{run_id}/trajectory/events', 'listTrajectoryEvents', 'Read the raw timeline of redacted event records.',
              TrajectoryEventPage, [run_id, *page])
    operation('/insights', 'getInsights', 'Read Profile health KPIs for a time window.', HealthInsights, [since, until])
    operation('/runs/{run_id}/interactions/{interaction_id}/answer', 'answerInteraction',
              'Record the first valid answer. Requires loopback, operator scope, same Origin and CSRF token. '
              'Forbidden in preview mode. A receipt confirms the commit, not downstream execution.',
              ActionReceipt, [run_id, interaction_id], body=InteractionAnswer)
    operation('/system', 'getSystem', 'Read safe Profile and service status.', SystemPanel)
    operation('/release-notice', 'getReleaseNotice',
              'Read the cached CLI release notice; refresh asynchronously without installing or restarting.',
              ReleaseNotice)
    operation('/system/restart', 'restartDaemon', 'Request a restart of the Profile daemon via the local supervisor. '
              'Requires loopback, operator scope, same Origin and CSRF token. Forbidden in preview mode. '
              'Refetch system status after acceptance; never retry automatically.', RestartReceipt,
              body=RestartRequest, accepted=True, conflict='A daemon restart is already in progress.')
    operation('/events', 'subscribeInvalidations',
              'SSE event `invalidate`: refetch affected GET views; no event history or replay. '
              'Reconnect by refetching visible views. Preview receives only visible resource invalidations.',
              None, stream=True)

    return {
        'openapi': '3.1.0',
        'info': {'title': 'Evolis Dashboard API', 'version': '1.0.0',
                 'description': 'Contract only; no runtime implementation is implied. Same-origin loopback '
                                'operator access; separately scoped tailnet preview is read-only.'},
        'paths': paths,
        'components': {'schemas': schemas, 'securitySchemes': {'DashboardCsrf': {
            'type': 'apiKey', 'in': 'header', 'name': 'X-Evolis-CSRF',
            'description': 'Local browser CSRF token bound to the operator; not standalone authentication.',
        }}},
    }


def openapi_json() -> str:
    return json.dumps(openapi_document(), ensure_ascii=False, indent=2, sort_keys=True) + '\n'


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--check', action='store_true', help='Fail if the existing artifact differs.')
    args = parser.parse_args()
    expected = openapi_json().encode('utf-8')
    if args.check:
        if not args.output.is_file() or args.output.read_bytes() != expected:
            parser.exit(1, f'{args.output} is missing or stale; regenerate the Dashboard API artifacts.\n')
    else:
        args.output.write_bytes(expected)


if __name__ == '__main__':
    main()
