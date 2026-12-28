"""Wire contract shared by train CLI JSON and Dashboard v1."""

from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from .dashboard_mutations import Count, RunId, WireModel
from .train_board import NativeDispatchReceipt, board_operations
from .train_fleet import fleet_operations
from .train_picker import picker_operations

__all__ = ['AddDependency', 'AddRun', 'AttachRun', 'ConfigTrain', 'DispatchReceipt', 'DispatchTrain', 'EjectTrain',
           'GraphEdit', 'PackReceipt', 'PackTrain', 'Pause', 'PauseTrain', 'PlanRun', 'RemoveRun', 'ReplaceRun',
           'Resume', 'TrainConfig',
           'ReconcileRollback', 'ReleaseDispatch', 'ReleaseReceipt', 'RollbackReceipt',
           'TrainGraph', 'TrainPlan', 'TrainTarget', 'train_operations']

TrainTarget = Literal['develop', 'main']
Commit = Annotated[str, StringConstraints(pattern=r'^[a-f0-9]{40}$')]
PackSize = Annotated[int, Field(ge=1, le=16)]
Note = Annotated[str, StringConstraints(min_length=1, max_length=300)]
Priority = Annotated[int, Field(ge=-100, le=100)]


class TrainNode(WireModel):
    run_id: RunId
    branch: str | None
    head_sha: Commit | None
    fixed_tag: str | None
    workflow_id: Literal['evolis-release-promote']
    status: Literal['pending', 'completed', 'landed', 'ejected', 'replaced']
    priority: Priority
    no_pack: bool
    after: list[RunId]


class TrainView(WireModel):
    target: TrainTarget
    revision: Count
    paused: bool
    pause_reason: str


class TrainDAGNode(WireModel):
    run_id: RunId
    source_run_id: RunId | None
    lifecycle: Literal['not_created', 'missing_run', 'running', 'awaiting_pin', 'failed', 'cancelled',
                       'ready_to_board', 'waiting_for_predecessors', 'landed', 'ejected', 'replaced']
    priority: Priority
    workflow_id: Literal['evolis-release-promote']
    no_pack: bool
    after: list[RunId]
    downstream: list[RunId]
    unlanded_predecessors: list[RunId]
    admission_wait_for: list[RunId]


class TrainDAG(WireModel):
    nodes: list[TrainDAGNode]
    startable: list[RunId]


class TrainGraph(TrainView):
    nodes: list[TrainNode]
    dag: TrainDAG


class BlockedRun(WireModel):
    run_id: RunId
    wait_for: list[RunId]
    reason: Literal['dependencies', 'pending', 'ejected', 'replaced']


class TrainCar(WireModel):
    run_id: RunId
    branch: str
    head_sha: Commit
    fixed_tag: str
    no_pack: bool


class TrainSplit(WireModel):
    reason: Literal['stable_single', 'no_pack', 'size_limit', 'line_overlap']
    related_run_ids: list[RunId]


class TrainBatch(WireModel):
    cars: list[TrainCar]
    waiting_for_landing: list[RunId]
    can_prepack: bool
    split: TrainSplit | None


class TrainAssembly(WireModel):
    batches: list[TrainBatch]


class TrainPlan(TrainView):
    ready: list[RunId]
    batches: list[list[RunId]]
    blocked: list[BlockedRun]
    assembly: TrainAssembly


class TrainConfig(TrainView):
    max_pack_size: PackSize


class RevisionInput(WireModel):
    revision: Count


class RunPlacement(RevisionInput):
    run_id: RunId
    priority: Priority = 0
    no_pack: bool = False


class AddRun(RunPlacement):
    action: Literal['add']


class PlanRun(RunPlacement):
    action: Literal['plan']


class AttachRun(RevisionInput):
    action: Literal['attach']
    run_id: RunId
    replacement: RunId


class AddDependency(RevisionInput):
    action: Literal['dep']
    run_id: RunId
    after: RunId


class RemoveRun(RevisionInput):
    action: Literal['remove']
    run_id: RunId


class ReplaceRun(RevisionInput):
    action: Literal['replace']
    run_id: RunId
    replacement: RunId


GraphEdit = Annotated[AddRun | PlanRun | AttachRun | AddDependency | RemoveRun | ReplaceRun,
                      Field(discriminator='action')]


class Pause(RevisionInput):
    action: Literal['pause']
    reason: Note


class Resume(RevisionInput):
    action: Literal['resume']


PauseTrain = Annotated[Pause | Resume, Field(discriminator='action')]


class EjectTrain(RevisionInput):
    run_id: RunId
    confirm: Literal['eject']


class ConfigTrain(RevisionInput):
    max_pack_size: PackSize


class PackTrain(RevisionInput):
    run_ids: Annotated[list[RunId], Field(min_length=1, max_length=16)]


class PackReceipt(WireModel):
    preparation: Literal['assembled_pending_verification'] | None = None
    target: TrainTarget
    revision: Count
    pack_id: RunId
    requested: list[RunId]
    accepted: list[RunId]
    ejected: list[RunId]
    status: Literal['prepared', 'blocked', 'no_candidate']
    blocked_reason: str | None
    base_sha: Commit | None
    head_sha: Commit | None
    version: str | None


class DispatchTrain(RevisionInput):
    pack_id: RunId


class ReleaseDispatch(DispatchTrain):
    confirm: Literal['release-unbound', 'release-cancelled']


class ReleaseReceipt(WireModel):
    target: TrainTarget
    revision: Count
    pack_id: RunId
    status: Literal['released']


class ReconcileRollback(DispatchTrain):
    confirm: Literal['verify-merged-rollback']
    pull_request: Annotated[str, StringConstraints(pattern=r'^[1-9][0-9]{0,18}$')]


class RollbackReceipt(ReleaseReceipt):
    merge_sha: Commit
    paused: Literal[True]


class DispatchReceipt(WireModel):
    preparation: Literal['assembled_pending_verification'] | None = None
    dispatch_receipt: NativeDispatchReceipt | None
    target: TrainTarget
    revision: Count
    pack_id: RunId
    base_sha: Commit
    head_sha: Commit
    tree_sha: Commit
    version: str
    run_ids: list[RunId]
    status: Literal['pending_promotion']


def train_operations(operation, parameter):
    board_operations(operation, parameter)
    fleet_operations(operation, parameter)
    picker_operations(operation, parameter)
    target = [parameter('target', TrainTarget, default='develop', description='Promotion target.')]
    for path, name, description, view in (
        ('graph', 'getTrainGraph', 'Read the Run DAG, lifecycle and downstream start candidates.', TrainGraph),
        ('queue', 'getTrainQueue', 'Read the current readiness and blocked dependencies.', TrainPlan),
        ('plan', 'getTrainPlan', 'Preview departure batches, cars and split reasons.', TrainPlan),
        ('config', 'getTrainConfig', 'Read the train policy for this Profile and target.', TrainConfig),
    ):
        operation('/train/' + path, name, description, view, target)
    for path, name, payload, view in (
        ('graph', 'editTrainGraph', GraphEdit, TrainGraph),
        ('pause', 'setTrainPause', PauseTrain, TrainConfig),
        ('eject', 'ejectTrainRun', EjectTrain, TrainPlan),
        ('config', 'setTrainConfig', ConfigTrain, TrainConfig),
        ('pack', 'prepareTrainPack', PackTrain, PackReceipt),
        ('dispatch', 'dispatchTrainPack', DispatchTrain, DispatchReceipt),
        ('release', 'releaseTrainDispatch', ReleaseDispatch, ReleaseReceipt),
        ('rollback', 'reconcileTrainRollback', ReconcileRollback, RollbackReceipt),
    ):
        operation('/train/' + path, name, 'Operator proxy, Origin, CSRF and exact queue revision required.',
                  view, target, body=payload)
