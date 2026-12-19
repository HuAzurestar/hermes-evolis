"""Read-only, Profile-scoped Dashboard Gateway history contracts."""

from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from .dashboard_mutations import Count, WireModel

__all__ = [
    'OPERATION_PATH', 'OPERATIONS_PATH', 'GatewayDetail', 'GatewayOperation', 'GatewayPage', 'GatewayStep',
    'gateway_operations',
]

OPERATIONS_PATH = '/gateway/operations'
OPERATION_PATH = OPERATIONS_PATH + '/{operation_id}'
_OperationId = Annotated[str, StringConstraints(pattern=r'^[0-9a-f]{64}$')]
_WindowHours = Annotated[int, Field(ge=1, le=720)]
_Endpoint = Literal['github', 'hermes', 'multica', 'gateway']


class GatewayOperation(WireModel):
    operation_id: _OperationId
    endpoint: str
    source: str
    purpose: str
    caller: str
    executor: str
    status: str
    updated_at: str | None
    run_id: str | None
    task: str | None
    issue: str | None
    reason: str | None
    transport: str | None
    step_count: Count


class GatewayStep(WireModel):
    timestamp: str | None
    action: str
    caller: str
    executor: str
    receipt: str | None
    reason: str | None
    source: str


class GatewayPage(WireModel):
    profile: str
    items: list[GatewayOperation]
    partial: bool
    truncated: bool
    window_hours: _WindowHours


class GatewayDetail(WireModel):
    profile: str
    operation: GatewayOperation
    steps: list[GatewayStep]


def gateway_operations(operation, parameter):
    filters = [
        parameter('window_hours', _WindowHours, default=24, description='History window in hours.'),
        parameter('endpoint', _Endpoint, description='Limit history to one endpoint; omit for all endpoints.'),
    ]
    identity = parameter('operation_id', _OperationId, location='path', description='Opaque operation identifier.')
    operation(OPERATIONS_PATH, 'listGatewayOperations', 'List redacted Gateway operations for this Profile.',
              GatewayPage, filters)
    operation(OPERATION_PATH, 'getGatewayOperation', 'Read one operation and its steps within the selected history.',
              GatewayDetail, [identity, *filters])
