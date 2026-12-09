"""Shared Dashboard wire primitives and Run mutation contracts."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

__all__ = ['CancelRunRequest', 'Count', 'NonEmpty', 'RecoverInteractionRequest', 'RunId', 'RunMutationReceipt',
           'RunRevisionRequest', 'WireModel', 'RunActionOptions']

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
