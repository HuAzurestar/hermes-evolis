"""Typed, non-dispatching train board contract for the Dashboard and CLI."""

from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from .dashboard_mutations import Count, RunId, WireModel

__all__ = ['AssemblyPreview', 'AssemblySelection', 'AssemblyTail', 'AssemblyView', 'BindDelivery', 'DagEdit',
           'DagView', 'DeclareWorkflow', 'NativeDispatchReceipt', 'SelectFirst', 'SetDependencies', 'SetPolicy',
           'TrainOperation', 'board_operations']

Digest = Annotated[str, StringConstraints(pattern='^[a-f0-9]{64}$')]
Identifier = Annotated[str, StringConstraints(pattern='^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$')]
Priority = Annotated[int, Field(ge=-100, le=100)]
Generation = Annotated[int, Field(ge=1)]
Workflow = Literal['evolis-development', 'evolis-release-promote']
Parents = Annotated[list[RunId], Field(max_length=500)]


class BoardMutation(WireModel):
    expected_revision: Count
    idempotency_key: Identifier


class DeclareWorkflow(BoardMutation):
    action: Literal['declare']
    workflow_id: Workflow
    project_id: Identifier
    issue_id: Identifier
    after: Parents
    priority: Priority = 0
    no_pack: bool = False


class ChangeNode(BoardMutation):
    node_id: RunId
    generation: Generation


class SetDependencies(ChangeNode):
    action: Literal['set_deps']
    after: Parents


class SetPolicy(ChangeNode):
    action: Literal['set_policy']
    priority: Priority
    no_pack: bool


class BindDelivery(ChangeNode):
    action: Literal['bind']
    run_id: RunId


class RemoveIntent(ChangeNode):
    action: Literal['remove']
    confirm: Literal['remove-unstarted']


class SelectFirst(ChangeNode):
    action: Literal['select_first']
    source_run_id: RunId
    previous_tail_operation_id: RunId
    expected_target_epoch: Count
    expected_queue_revision: Count
    confirm: Literal['select-single-before-tail']


DagEdit = Annotated[DeclareWorkflow | SetDependencies | SetPolicy | BindDelivery | RemoveIntent | SelectFirst,
                    Field(discriminator='action')]


class BoardPin(WireModel):
    node_id: RunId
    generation: Generation


class AssemblyPreview(BoardMutation):
    action: Literal['preview']
    expected_target_epoch: Count
    plan_id: Digest
    ordered_nodes: Annotated[list[BoardPin], Field(min_length=1, max_length=16)]


class TrainOperation(WireModel):
    operation_id: RunId
    committed_revision: Count
    action: Literal['declare', 'set_deps', 'set_policy', 'bind', 'remove', 'preview', 'select_first']
    resource_ref: RunId | Digest
    status: Literal['succeeded']


class NodeEligibility(WireModel):
    eligible: bool
    blocked_by: list[RunId]
    reason: Literal['waiting_for_landing', 'awaiting_pin', 'already_bound', 'paused', 'landed', 'unavailable'] | None
    actions: list[Literal['bind', 'remove', 'set_policy', 'set_deps']]


class BoardNode(BoardPin):
    project_id: Identifier
    issue_id: Identifier
    workflow_id: Workflow
    definition_digest: Digest
    run_id: RunId | None
    source_run_id: RunId | None
    lifecycle: Literal['declared', 'bound', 'ready', 'reserved', 'landed', 'unavailable']
    after: Parents
    priority: Priority
    no_pack: bool
    eligibility: NodeEligibility
    landing_receipt: str | None


class BoardEdge(WireModel):
    predecessor: RunId
    successor: RunId


class BoardView(WireModel):
    revision: Count
    target: Literal['develop']
    target_epoch: Count
    queue_revision: Count
    paused: bool


class DagView(BoardView):
    schema_id: Literal['train.dag.v1']
    nodes: list[BoardNode]
    edges: list[BoardEdge]


class AssemblyCar(BoardPin):
    source_run_id: RunId
    fixed_tag: str
    head_sha: Annotated[str, StringConstraints(pattern='^[a-f0-9]{40}$')]
    no_pack: bool


class BatchMember(AssemblyCar):
    project_id: Identifier
    issue_id: Identifier
    workflow_id: Workflow
    definition_digest: Digest


class AssemblyWait(BoardPin):
    source_run_id: RunId | None
    workflow_id: Workflow
    reason: Literal['waiting_for_landing', 'awaiting_pin', 'already_bound', 'paused', 'unavailable']
    blocked_by: list[RunId]


class NativeDispatchReceipt(WireModel):
    """Committed native dispatch state. Never an approval, preview or claim credential."""

    operation_id: RunId
    target: Literal['develop']
    pack_id: RunId
    pack_run_id: RunId
    promotion_run_id: RunId | None
    queue_revision: Count
    manifest_digest: Digest
    selection_digest: Digest
    source_run_ids: Annotated[list[RunId], Field(min_length=2, max_length=16)]
    base_sha: Annotated[str, StringConstraints(pattern='^[a-f0-9]{40}$')]
    head_sha: Annotated[str, StringConstraints(pattern='^[a-f0-9]{40}$')]
    tree_sha: Annotated[str, StringConstraints(pattern='^[a-f0-9]{40}$')]
    version: str
    status: Literal['reserved', 'promotion_bound', 'completed', 'released', 'post_smoke_failed', 'rollback_reconciled']
    reason: Literal['awaiting_promotion_binding', 'awaiting_promotion_outcome', 'post_smoke_failed'] | None
    merge_sha: Annotated[str, StringConstraints(pattern='^[a-f0-9]{40}$')] | None
    smoke_status: Literal['passed', 'failed'] | None
    rollback_merge_sha: Annotated[str, StringConstraints(pattern='^[a-f0-9]{40}$')] | None


class AssemblyBatch(WireModel):
    members: list[BatchMember]
    plan_id: Digest
    cars: list[AssemblyCar]
    split_reason: str | None
    dispatchable: Literal[False]
    blocked_by: list[Literal['slot_busy', 'paused', 'native_workflow_required']]


class AssemblySelection(WireModel):
    """Historical selection only. A matching local revision is not live authorization."""

    schema_id: Literal['train.selection.v1']
    dispatch_receipt: NativeDispatchReceipt | None
    target: Literal['develop']
    operation_id: RunId
    pack_run_id: RunId
    plan_id: Digest
    base_sha: Annotated[str, StringConstraints(pattern='^[a-f0-9]{40}$')]
    cars: Annotated[list[AssemblyCar], Field(min_length=2, max_length=16)]
    queue_revision: Count
    selection_revision: Count
    current_revision: Count
    stale: bool
    dispatchable: Literal[False]


class DispatchSlot(WireModel):
    dispatch_receipt: NativeDispatchReceipt | None
    train_id: RunId
    promotion_run_id: RunId | None
    pack_run_id: RunId | None
    phase: str
    source_run_ids: list[RunId]
    base_sha: str | None
    manifest_digest: Digest | None
    approval_ref: str | None
    await_state: str | None
    integration_test: str | None


class TailReservation(WireModel):
    operation_id: RunId
    pack_run_id: RunId
    selection_revision: Count
    plan_id: Digest
    base_sha: Annotated[str, StringConstraints(pattern='^[a-f0-9]{40}$')]
    cars: Annotated[list[AssemblyCar], Field(min_length=2, max_length=16)]


class AssemblyTail(BoardView):
    """Local front and next-batch owner in one snapshot. Not live Git or approval evidence."""

    schema_id: Literal['train.assembly-tail.v1']
    reservation_revision: Count
    dispatch_slot: DispatchSlot | None
    reservation: TailReservation | None
    dispatchable: Literal[False]


class FirstBatchComparison(WireModel):
    """Compare ordered heads only. A match is not permission to reserve or dispatch."""

    status: Literal['aligned', 'empty', 'conflict', 'unavailable']
    reason: Literal['paused', 'tail_reserved', 'unverified_front', 'unlinked_source', 'waiting_for_landing',
                    'ineligible_source', 'missing_batch', 'different_order', 'different_no_pack',
                    'different_members'] | None
    suggested_action: Literal['inspect_pause', 'inspect_tail', 'refresh_front', 'review_bindings', 'wait_for_landing',
                              'review_dependencies', 'review_priorities', 'review_no_pack', 'review_batch_rules'] | None
    preview_source_run_ids: list[RunId]
    queue_source_run_ids: list[RunId] | None


class AssemblyView(BoardView):
    schema_id: Literal['train.assembly.v1']
    dispatch_slot: DispatchSlot | None
    deferred_source_run_ids: list[RunId]
    unlinked_source_run_ids: list[RunId]
    batches: list[AssemblyBatch]
    first_batch_comparison: FirstBatchComparison
    previous_tail_operation_id: RunId | None
    blocked: list[RunId]
    waiting: list[AssemblyWait]
    preview_only: Literal[True]


def board_operations(operation, parameter):
    target = [parameter('target', Literal['develop'], default='develop', description='Only develop is available.')]
    identity = parameter('operation_id', RunId, location='path', description='Committed local operation.')
    operation('/train/dag', 'getTrainDag', 'Workflow intents, bindings and hard dependencies.', DagView)
    operation('/train/dag', 'editTrainDag', 'Edit intents or select one car before a retired tail. Never dispatch.',
              TrainOperation, body=DagEdit)
    operation('/train/assembly', 'getTrainAssembly',
              'Compare first batches without reordering or authorizing dispatch.', AssemblyView, target)
    operation('/train/assembly', 'previewTrainAssembly', 'Record exact preview only; never dispatch.',
              TrainOperation, target, body=AssemblyPreview)
    operation('/train/assembly-tail', 'getTrainAssemblyTail', 'Read the local next batch owner.', AssemblyTail, target)
    operation('/train/assembly/{operation_id}', 'getTrainSelection', 'Read a selection, never approval.',
              AssemblySelection, [identity])
    operation('/train/operations/{operation_id}', 'getTrainOperation', 'Read local operation.',
              TrainOperation, [identity])
