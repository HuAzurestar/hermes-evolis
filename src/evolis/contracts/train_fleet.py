"""Profile-owned trains. A reservation is local coordination, never release authority."""

from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from .dashboard_mutations import Count, RunId, WireModel
from .train_board import Digest, Identifier, NativeDispatchReceipt
from .train_sources import SourcePage

__all__ = ['FleetCommand', 'FleetReceipt', 'FleetView', 'fleet_operations']

TrainId = Annotated[str, StringConstraints(pattern=r'^([a-f0-9]{32}|default-develop|default-main)$')]
Profile = Annotated[str, StringConstraints(pattern=r'^[a-z0-9][a-z0-9_-]{0,63}$')]
Text = Annotated[str, StringConstraints(min_length=1, max_length=160)]
Target = Literal['develop', 'main']


# Legacy queues can contain operator-authored placeholder IDs, not only Run UUIDs.
NodeId = Annotated[str, StringConstraints(min_length=1)]


class FleetEvent(WireModel):
    event_id: int
    created_at: str
    action: str
    pack_id: str | None
    operation_id: str | None
    promotion_run_id: str | None


class FleetEntry(WireModel):
    train_id: TrainId
    name: Text
    target: Target | None
    revision: Count
    legacy: bool
    projects: list[Identifier]
    profiles: list[Profile]
    paused: bool
    pause_reason: str
    reservation: Identifier | None
    target_busy: bool
    dispatch_receipt: NativeDispatchReceipt | None = None
    ready: list[NodeId]
    batches: list[list[NodeId]]
    nodes: list['FleetNode']


class FleetNode(WireModel):
    run_id: NodeId
    after: list[NodeId]
    status: Literal['pending', 'completed', 'landed', 'ejected', 'replaced']
    fixed_tag: str | None
    head: str | None
    pack_run_id: NodeId | None = None
    automatic_stage: str | None = None
    promotion_run_id: NodeId | None = None
    landing_sha: str | None = None
    no_pack: bool
    priority: int
    blocked_by: list[NodeId]


class FleetView(WireModel):
    repository: Literal['HuAzurestar/hermes-evolis']
    trains: list[FleetEntry]


class FleetReceipt(WireModel):
    operation_id: Identifier
    train_id: TrainId
    revision: Count
    action: Literal['create', 'edit', 'pause', 'resume', 'add', 'dependencies', 'reserve', 'release',
                    'declare', 'bind', 'packing', 'associate']


class Mutation(WireModel):
    expected_revision: Count
    idempotency_key: Identifier


class CreateFleetTrain(Mutation):
    action: Literal['create']
    name: Text
    target: Target | None = None
    projects: Annotated[list[Identifier], Field(max_length=256)] = Field(default_factory=list)
    profiles: Annotated[list[Profile], Field(max_length=256)] = Field(default_factory=list)


class EditFleetTrain(Mutation):
    action: Literal['edit']
    name: Text
    train_id: TrainId
    target: Target | None
    projects: Annotated[list[Identifier], Field(max_length=256)]
    profiles: Annotated[list[Profile], Field(max_length=256)]


class Change(Mutation):
    train_id: TrainId


class PauseFleetTrain(Change):
    action: Literal['pause']
    reason: Text


class ResumeFleetTrain(Change):
    action: Literal['resume']


class FleetDependencies(Change):
    action: Literal['dependencies']
    run_id: RunId
    after: Annotated[list[RunId], Field(max_length=500)]


class AddFleetSource(Change):
    action: Literal['add']
    run_id: RunId
    version: Digest
    after: Annotated[list[RunId], Field(max_length=500)] = Field(default_factory=list)
    priority: Annotated[int, Field(ge=-100, le=100)] = 0
    no_pack: bool = False


class ReserveFleetTarget(Change):
    action: Literal['reserve']


class ReleaseFleetTarget(Change):
    action: Literal['release']
    reservation: Identifier


FleetCommand = Annotated[CreateFleetTrain | EditFleetTrain | PauseFleetTrain | ResumeFleetTrain | AddFleetSource
                         | FleetDependencies | ReserveFleetTarget | ReleaseFleetTarget, Field(discriminator='action')]


def fleet_operations(operation, parameter):

    operation('/train/fleet', 'getTrainFleet', 'Read trains, dependencies and plans without dispatch.', FleetView, [
        parameter('train_id', TrainId, description='Stable train ID.'),
        parameter('project', Identifier, description='Project membership filter.'),
        parameter('profile_id', Profile, description='Profile membership filter, never a storage selector.')])
    operation('/train/fleet', 'controlTrainFleet', 'Revisioned operator change. Does not start a Run or land a batch.',
              FleetReceipt, body=FleetCommand)
    operation('/train/sources', 'getTrainSources', 'Operator: search local hot-test candidate Runs, ordered by Run ID.',
              SourcePage, [parameter('project', Identifier, description='Project UUID.'),
                           parameter('issue', Text, description='Issue key or UUID.'),
                           parameter('keyword', Text, description='Search the entire Profile before pagination.'),
                           parameter('cursor', Digest, description='Cursor for this search snapshot.'),
                           parameter('limit', Annotated[int, Field(ge=1, le=100)], default=25,
                                     description='Maximum number of candidates.')])
