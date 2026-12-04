"""v0.4 trajectory and redacted Dataset contracts; no recorder or exporter."""

from collections.abc import Iterator
from datetime import timezone
from typing import Annotated, Generic, Literal, Protocol, TypeVar

from pydantic import (AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints,
                      field_validator, model_validator)

from .vcs import validate_repo_key

__all__ = [
    'DATASET_SCHEMA', 'EVENT_SCHEMA', 'RUN_HEADER_SCHEMA', 'DatasetCase', 'DatasetEvent',
    'DiagnosticEventType', 'ErrorClass', 'ExperimentVector', 'FrictionCode',
    'FrictionDataset', 'RepoWorkSnapshot', 'RunHeader', 'TokenUsage', 'TrajectoryCost',
    'TrajectoryEvent', 'TrajectoryStore', 'WorkSnapshot',
]

EVENT_SCHEMA = 'evolis.trajectory_event/v1'
RUN_HEADER_SCHEMA = 'evolis.trajectory_run_header/v1'
DATASET_SCHEMA = 'evolis.friction_dataset/v1'

_Identifier = Annotated[str, StringConstraints(min_length=1, max_length=512,
                                               pattern=r'^[^\s\x00-\x1f\x7f]+$')]
_RepoKey = Annotated[str, StringConstraints(pattern=r'^[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}$')]
_Commit = Annotated[str, StringConstraints(pattern=r'^(?:[0-9a-f]{40}|[0-9a-f]{64})$')]
_Count = Annotated[int, Field(ge=0, le=2**63 - 1)]

ErrorClass = Literal[
    'network_transient', 'host_approval', 'state_desync', 'idle_spin',
    'validation_contract', 'model_provider', 'timeout', 'permission_policy',
]
FrictionCode = Literal['F1', 'F2', 'F3', 'F4', 'F5', 'F6', 'F7']
DiagnosticEventType = Literal[
    'friction_detected', 'budget_guard_triggered', 'human_wait_span',
    'host_approval_event', 'delivery_lifecycle', 'secret_used', 'human_decision',
]


class _Contract(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', frozen=True,
                              hide_input_in_errors=True, allow_inf_nan=False,
                              serialize_by_alias=True)


class TokenUsage(_Contract):
    """Disjoint billing counts except reasoning, which is included in output."""

    input: _Count | None = None
    output: _Count | None = None
    cache_read: _Count | None = None
    cache_write: _Count | None = None
    reasoning: _Count | None = None


class TrajectoryCost(_Contract):
    usd: Annotated[float, Field(ge=0)]
    source: _Identifier


_EventType = TypeVar('_EventType', bound=str)


class _EventFields(_Contract, Generic[_EventType]):
    event_type: _EventType
    error_class: ErrorClass | None = None
    friction_code: FrictionCode | None = None
    duration_ms: _Count | None = None

    @model_validator(mode='after')
    def check_friction_code(self):
        if (self.event_type == 'friction_detected') != (self.friction_code is not None):
            raise ValueError('A friction code is required on friction_detected and forbidden elsewhere.')
        return self


class TrajectoryEvent(_EventFields[_Identifier]):
    schema_id: Literal['evolis.trajectory_event/v1'] = Field(alias='schema')
    run_id: _Identifier
    turn_id: _Identifier | None = None
    tool_call_id: _Identifier | None = None
    ts: AwareDatetime
    host_runtime: _Identifier | None = None
    model_id: _Identifier | None = None
    tokens: TokenUsage | None = None
    cost: TrajectoryCost | None = None
    account_label: _Identifier | None = None

    @field_validator('ts')
    @classmethod
    def normalize_timestamp(cls, timestamp):
        try:
            return timestamp.astimezone(timezone.utc)
        except (OverflowError, ValueError):
            raise ValueError('Invalid trajectory timestamp.') from None


class ExperimentVector(_Contract):
    asset_refs: dict[_Identifier, _Identifier]
    fingerprints: dict[_Identifier, _Identifier]
    runtime: _Identifier
    model: _Identifier | None = None
    tier: Literal[1, 2, 3]
    baseline: Annotated[dict[_RepoKey, _Commit], Field(min_length=1)]

    @field_validator('tier', mode='before')
    @classmethod
    def check_integer_tier(cls, tier):
        if type(tier) is not int:
            raise ValueError('Host tier must be an integer.')
        return tier


class RepoWorkSnapshot(_Contract):
    head_sha: _Commit
    branch: _Identifier | None = None
    dirty: bool | None = None


class WorkSnapshot(_Contract):
    """Active checkout state, not tracker resources or execution authorization."""

    repositories: Annotated[dict[_RepoKey, RepoWorkSnapshot], Field(min_length=1)]

    def validate_v04_execution(self) -> None:
        """Keep the serialized shape extensible; restrict active execution to primary."""
        if len(self.repositories) != 1:
            raise ValueError('v0.4 execution requires exactly one active repository.')
        validate_repo_key(next(iter(self.repositories)))


class RunHeader(_Contract):
    schema_id: Literal['evolis.trajectory_run_header/v1'] = Field(alias='schema')
    run_id: _Identifier
    repository: _Identifier
    sha: _Commit
    prompt_fp: _Identifier | None = None
    experiment_vector: ExperimentVector
    work_snapshot: WorkSnapshot

    def validate_v04_execution(self) -> None:
        self.work_snapshot.validate_v04_execution()


class TrajectoryStore(Protocol):
    """Storage interface for validated v1 headers and events, not the legacy JSONL API."""

    def write_header(self, header: RunHeader) -> None: ...

    def read_header(self, run_id: str) -> RunHeader | None: ...

    def append_event(self, event: TrajectoryEvent) -> None: ...

    def iter_events(self, run_id: str) -> Iterator[TrajectoryEvent]:
        """Yield events in append order, empty for an unknown run."""
        ...


class DatasetEvent(_EventFields[DiagnosticEventType]):
    """Allowlisted observation; deliberately not a subclass of TrajectoryEvent."""

    offset_ms: _Count


class DatasetCase(_Contract):
    events: Annotated[list[DatasetEvent], Field(min_length=1)]

    @model_validator(mode='after')
    def check_order(self):
        if any(a.offset_ms > b.offset_ms for a, b in zip(self.events, self.events[1:])):
            raise ValueError('Dataset events must have nondecreasing offsets.')
        return self


class FrictionDataset(_Contract):
    """Redacted YAML document after safe loading as plain JSON-compatible values."""

    schema_id: Literal['evolis.friction_dataset/v1'] = Field(alias='schema')
    cases: list[DatasetCase]
