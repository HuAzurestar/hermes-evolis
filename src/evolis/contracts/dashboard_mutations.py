"""Shared Dashboard wire primitives and Run mutation contracts."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

__all__ = ['CancelRunRequest', 'Count', 'NonEmpty', 'RecoverInteractionRequest', 'RunId', 'RunMutationReceipt',
           'RunRevisionRequest', 'WireModel', 'RunActionOptions', 'HostApprovalList', 'HostApprovalRequest',
           'HostApprovalResult', 'host_approval_operations']

RunId = Annotated[str, StringConstraints(pattern=r'^[0-9a-f]{32}$')]
NonEmpty = Annotated[str, StringConstraints(min_length=1)]
Count = Annotated[int, Field(ge=0)]


class WireModel(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', allow_inf_nan=False, hide_input_in_errors=True)


class RunRevisionRequest(WireModel):
    expected_revision: Count


class CancelRunRequest(RunRevisionRequest):
    confirm: Literal['cancel']
    reason: Annotated[str, StringConstraints(max_length=1000)] = ''
    prune_worktree: bool = False


class RecoverInteractionRequest(RunRevisionRequest):
    claim_id: NonEmpty
    interaction_id: NonEmpty


class RunMutationReceipt(WireModel):
    run_id: RunId
    revision: Count


class RunActionOptions(RunRevisionRequest):
    cancel: bool
    wake: bool
    retry_ready: bool
    pause: bool = False
    resume: bool = False
    recovery: RecoverInteractionRequest | None


HostChoice = Literal['once', 'deny']
HostIdentity = Annotated[str, StringConstraints(pattern=r'^[A-Za-z0-9_.:-]{1,128}$')]


class HostApprovalOffer(WireModel):
    request_id: HostIdentity
    authority_epoch: Count
    instance_id: HostIdentity
    choices: Annotated[list[HostChoice], Field(min_length=1, max_length=2)]


class HostApprovalList(WireModel):
    status: Literal['ready', 'unavailable']
    approvals: Annotated[list[HostApprovalOffer], Field(max_length=16)]


class HostApprovalRequest(RunRevisionRequest):
    request_id: HostIdentity
    authority_epoch: Count
    instance_id: HostIdentity
    choice: HostChoice


class HostApprovalResult(WireModel):
    status: Literal['resolved', 'unconfirmed', 'refused']


def host_approval_operations(operation, run_id):
    operation('/runs/{run_id}/host-approvals/inspect', 'inspectHostApprovals',
              'Inspect bounded host approval offers for the current binding. Operator, Origin and CSRF required.',
              HostApprovalList, [run_id], body=RunRevisionRequest)
    operation('/runs/{run_id}/host-approvals/respond', 'respondHostApproval',
              'Answer one exact host prompt once or deny it. Operator, Origin and CSRF required.',
              HostApprovalResult, [run_id], body=HostApprovalRequest)
