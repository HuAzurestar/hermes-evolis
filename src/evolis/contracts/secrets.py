"""Secret-grant metadata only; no lookup, material, approval or enforcement here."""

from datetime import timezone
from typing import Annotated, Literal

from pydantic import AfterValidator, AwareDatetime, Field, field_validator, model_validator

from ..env_secrets import validate_env_name
from .config import ProjectKey
from .rpc import Identifier, RunId, ToolName, WireModel

__all__ = ['GrantBinding', 'GrantRequest', 'Scope', 'SecretError', 'SecretErrorCode',
           'SecretGrant', 'SecretName', 'SecretUsed']

SecretName = Annotated[str, AfterValidator(validate_env_name)]
Scope = Literal['profile', 'project', 'run']


def _utc(timestamp):
    try:
        return timestamp.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        raise ValueError('Invalid secret authorization timestamp.') from None


class GrantBinding(WireModel):
    scope: Scope
    project: ProjectKey | None = None
    run_id: RunId
    task: Identifier
    tool: ToolName
    secret: SecretName

    @model_validator(mode='after')
    def scope_subject(self):
        if (self.scope == 'project') != (self.project is not None):
            raise ValueError('Only project-scoped secrets require a project key.')
        return self


class GrantRequest(GrantBinding):
    expires_at: AwareDatetime
    max_uses: Annotated[int, Field(ge=1, le=2**31 - 1)]

    @field_validator('expires_at')
    @classmethod
    def normalize_expiry(cls, timestamp):
        return _utc(timestamp)


class SecretGrant(WireModel):
    """Receipt issued after approval; a grant ID is not a bearer credential."""

    grant_id: Identifier
    request: GrantRequest


SecretErrorCode = Literal['approval_required', 'grant_not_found', 'scope_mismatch',
                          'expired', 'revoked', 'uses_exhausted', 'not_declared',
                          'tool_not_allowed', 'secret_unavailable']


class SecretError(WireModel):
    code: SecretErrorCode


class SecretUsed(WireModel):
    event: Literal['secret_used']
    grant_id: Identifier
    scope: Scope
    run_id: RunId
    task: Identifier
    tool: ToolName
    secret: SecretName
    used_at: AwareDatetime
    use_number: Annotated[int, Field(ge=1, le=2**31 - 1)]

    @field_validator('used_at')
    @classmethod
    def normalize_used_at(cls, timestamp):
        return _utc(timestamp)
