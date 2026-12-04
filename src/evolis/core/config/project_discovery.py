"""Read-only Multica discovery for Project configuration, independent of the Dashboard.

Callers select an explicit named connection and, for agents and runtime hosts,
an explicit workspace UUID. Results are live discovery, not saved Project
routes or permission to use a resource. A host here is a Multica runtime record;
we do not inspect local machines or infer a host's readiness from connectivity.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Literal, cast

from ...connectors.multica.multica_integration import (
    MulticaReadFailure,
    _command,
    _load,
    _named,
    _platform,
    _read_json,
    _require_workspace,
    _rows,
    _text,
    _uuid,
    _workspaces,
)

Platform = Literal['linux', 'macos', 'windows']
AgentStatus = Literal['idle', 'working', 'online', 'offline', 'busy']
RuntimeStatus = Literal['online', 'offline']


@dataclass(frozen=True)
class WorkspaceSummary:
    id: str
    slug: str
    name: str


@dataclass(frozen=True)
class AgentSummary:
    id: str
    workspace_id: str
    name: str
    runtime_id: str | None
    status: AgentStatus | None
    platform: Platform | None


@dataclass(frozen=True)
class RuntimeHostSummary:
    id: str
    workspace_id: str
    name: str
    status: RuntimeStatus | None
    platform: Platform | None


def _route(profile_root: str | Path, connection_name: str):
    cfg = _load(profile_root)
    connection = _named(cfg, connection_name)
    command, env = _command(connection, cfg)
    return connection, command, env


def _name(value: object, fallback: str, env: dict[str, str]) -> str:
    # Labels are provider-supplied display text, not trusted instructions. Do
    # not expose an echoed configured token even in an allowed display field.
    token = env.get('MULTICA_TOKEN')
    if isinstance(value, str) and _text(value) and (not token or token not in value):
        return value
    return fallback


def list_workspaces(profile_root: str | Path, connection_name: str) -> tuple[WorkspaceSummary, ...]:
    """List the intersection of connection policy and current CLI membership."""
    connection, command, env = _route(profile_root, connection_name)
    return tuple(WorkspaceSummary(w['id'], w['slug'], _name(w['name'], w['slug'], env))
                 for w in _workspaces(connection, command, env))


def _scoped_rows(command: list[str], env: dict[str, str], workspace_id: str,
                 resource: Literal['agent', 'runtime']) -> Iterator[dict]:
    argv = [*command, '--workspace-id', workspace_id, resource, 'list', '--output', 'json']
    seen = set()
    for row in _rows(_read_json(argv, env), resource + 's'):
        row_id = row.get('id')
        if row.get('workspace_id') != workspace_id or not _uuid(row_id) or row_id in seen:
            raise MulticaReadFailure('invalid_response')
        seen.add(row_id)
        yield row


def list_agents(profile_root: str | Path, connection_name: str, workspace_id: str) -> tuple[AgentSummary, ...]:
    """List active agents. Runtime IDs are references, not verified bindings."""
    connection, command, env = _route(profile_root, connection_name)
    _require_workspace(connection, workspace_id, command, env)
    result = []
    for row in _scoped_rows(command, env, workspace_id, 'agent'):
        if row.get('archived_at'):
            continue
        runtime_id = row.get('runtime_id')
        status = row.get('status')
        result.append(AgentSummary(
            id=row['id'], workspace_id=workspace_id, name=_name(row.get('name'), row['id'], env),
            runtime_id=runtime_id if _uuid(runtime_id) else None,
            status=cast(AgentStatus, status) if status in ('idle', 'working', 'online', 'offline', 'busy') else None,
            platform=cast(Platform | None, _platform(row)),
        ))
    return tuple(result)


def list_runtimes(profile_root: str | Path, connection_name: str,
                  workspace_id: str) -> tuple[RuntimeHostSummary, ...]:
    """List runtime hosts in scope, including offline and unassigned runtimes."""
    connection, command, env = _route(profile_root, connection_name)
    _require_workspace(connection, workspace_id, command, env)
    result = []
    for row in _scoped_rows(command, env, workspace_id, 'runtime'):
        status = row.get('status')
        result.append(RuntimeHostSummary(
            id=row['id'], workspace_id=workspace_id,
            name=_name(row.get('display_name'), _name(row.get('name'), row['id'], env), env),
            status=cast(RuntimeStatus, status) if status in ('online', 'offline') else None,
            platform=cast(Platform | None, _platform(row)),
        ))
    return tuple(result)
