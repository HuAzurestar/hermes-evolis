"""Allowlisted Dashboard integration summary."""

from typing import Annotated, Literal

from pydantic import StringConstraints

from .dashboard_mutations import Count, NonEmpty, WireModel

__all__ = [
    'IntegrationStatus', 'IntegrationConfiguration', 'IntegrationProviders', 'MulticaConnectionRequest',
    'MulticaConnectionTest', 'MulticaWorkspaceRequest', 'MulticaWorkspaces', 'MulticaAgents', 'integration_operations',
]

_ConnectionName = Annotated[str, StringConstraints(pattern=r'^[a-zA-Z0-9_-](?:[a-zA-Z0-9_.-]{0,126}[a-zA-Z0-9_-])?$')]
_UUID = Annotated[str, StringConstraints(pattern=r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$')]


class _HostStatus(WireModel):
    adapter: Literal['implemented', 'reserved']
    local_cli: Literal['detected', 'not_detected', 'not_checked']


class IntegrationProviders(WireModel):
    github_registry: Literal['configured', 'empty', 'not_present', 'unavailable']
    github_repository_count: Count | None
    github_cli_detected: bool
    s3: Literal['reserved']
    hermes: _HostStatus
    claude_code: _HostStatus
    pi: _HostStatus
    codex: _HostStatus
    antigravity: _HostStatus


class MulticaConnectionRequest(WireModel):
    connection: _ConnectionName


class MulticaWorkspaceRequest(MulticaConnectionRequest):
    workspace_id: _UUID


class MulticaConnectionTest(WireModel):
    ok: Literal[True]
    workspace_count: Count


class _MulticaWorkspace(WireModel):
    is_default: bool = False
    id: _UUID
    slug: NonEmpty | None
    name: NonEmpty | None


class MulticaWorkspaces(WireModel):
    workspaces: list[_MulticaWorkspace]


class _MulticaAgent(WireModel):
    id: _UUID
    name: NonEmpty | None
    status: Literal['idle', 'working', 'online', 'offline', 'busy'] | None
    online: bool | None
    platform: Literal['windows', 'macos', 'linux'] | None


class MulticaAgents(WireModel):
    workspace_id: _UUID
    agents: list[_MulticaAgent]


class IntegrationStatus(WireModel):
    enabled: bool
    default_connection: NonEmpty | None
    connection_count: Count


class IntegrationConfiguration(WireModel):
    revision: Annotated[str, StringConstraints(pattern=r'^[0-9a-f]{64}$')]
    settings_json: Annotated[str, StringConstraints(max_length=16000)]


def integration_operations(operation):
    operation('/integrations', 'getIntegrations', 'Read saved Multica integration status without contacting Multica.',
              IntegrationStatus)
    path = '/integrations/configuration'
    operation(path, 'getIntegrationConfiguration', 'Read local non-secret Multica settings. Operator proxy required.',
              IntegrationConfiguration)
    operation(path, 'saveIntegrationConfiguration',
              'Save revision-bound local Multica settings. Operator and CSRF required.',
              IntegrationConfiguration, body=IntegrationConfiguration)
    operation('/integrations/providers', 'getIntegrationProviders',
              'Read saved GitHub registry and local runtime detection. Does not check authentication or health.',
              IntegrationProviders)
    for suffix, operation_id, description, result, request in (
        ('test', 'testMulticaConnection', 'Check a saved Multica connection', MulticaConnectionTest,
         MulticaConnectionRequest),
        ('workspaces', 'discoverMulticaWorkspaces', 'Discover permitted Multica workspaces', MulticaWorkspaces,
         MulticaConnectionRequest),
        ('agents', 'discoverMulticaAgents', 'Discover agents in a permitted Multica workspace', MulticaAgents,
         MulticaWorkspaceRequest),
    ):
        operation('/integrations/multica/' + suffix, operation_id,
                  description + ' with a provider read. Operator, Origin and CSRF required.', result, body=request,
                  conflict='Multica is not enabled for this Profile.')
