"""Opt-in v0.4 configuration contracts; existing runtime loaders are unchanged."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from ..project_context import _parse

DAEMON_CONFIG = 'evolis.yaml'
PROJECTS_CONFIG = 'evolis/projects.yaml'
ProjectKey = Annotated[str, StringConstraints(pattern=r'^[a-z0-9][a-z0-9_-]{0,63}$')]
Port = Annotated[int, Field(ge=1, le=65535)]
Timeout = Annotated[int, Field(ge=1, le=120000)]


class ConfigModel(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', hide_input_in_errors=True,
                              revalidate_instances='always')


class DaemonConfig(ConfigModel):
    connect_timeout_ms: Timeout = 500
    request_timeout_ms: Timeout = 5000


class EvolisConfig(ConfigModel):
    daemon: DaemonConfig = Field(default_factory=DaemonConfig)


_TIMEOUT_ENV = {
    'EVOLIS_DAEMON_CONNECT_TIMEOUT_MS': 'connect_timeout_ms',
    'EVOLIS_DAEMON_REQUEST_TIMEOUT_MS': 'request_timeout_ms',
}


def resolve_config(*, yaml=None, env=None, cli=None) -> EvolisConfig:
    """Resolve explicit inputs without reading files, argv or ambient environment."""
    base = EvolisConfig.model_validate({} if yaml is None else yaml)
    daemon = base.daemon.model_dump()
    env = {} if env is None else env
    for name, field in _TIMEOUT_ENV.items():
        if name in env:
            value = env[name]
            if not isinstance(value, str) or not value.isascii() or not value.isdecimal() or len(value) > 6:
                raise ValueError('Invalid daemon timeout environment override.')
            value = int(value)
            if not 1 <= value <= 120000:
                raise ValueError('Invalid daemon timeout environment override.')
            daemon[field] = value
    if cli is not None:
        # CLI parsing happens before resolution. Only supplied fields override.
        daemon.update(DaemonConfig.model_validate(cli).model_dump(exclude_unset=True))
    return EvolisConfig(daemon=DaemonConfig.model_validate(daemon))


class ResourceRefs(ConfigModel):
    repositories: ProjectKey | None = None
    collaboration: ProjectKey | None = None
    trackers: ProjectKey | None = None
    hosts: ProjectKey | None = None


class MatchRules(ConfigModel):
    multica_project_id: str | list[str] | None = None
    issue_prefix: str | list[str] | None = None
    title_prefix: str | list[str] | None = None
    label: str | list[str] | None = None


class MulticaRoute(ConfigModel):
    connection: ProjectKey
    workspace_id: str
    project_id: str


class MulticaInventory(ConfigModel):
    connection: ProjectKey
    workspace_id: str
    agent_ids: list[str]
    runtime_ids: list[str]


class PreviewPolicy(ConfigModel):
    exposure_mode: Literal['tailscale', 'lan', 'local']
    public_origin: str | None = None
    allowed_tailscale_users: list[str] = Field(default_factory=list)
    ports: list[Port] = Field(default_factory=list)
    path_prefix: str | None = None


class Host(ConfigModel):
    platform: Literal['macos', 'windows', 'linux']
    capabilities: list[ProjectKey] = Field(default_factory=list)
    preview: PreviewPolicy | None = None


class Project(ConfigModel):
    repositories: Annotated[dict[ProjectKey, str], Field(min_length=1)]
    defaults: ResourceRefs = Field(default_factory=ResourceRefs)
    multica: list[MulticaRoute] = Field(default_factory=list)
    workflow_configs: dict[ProjectKey, ResourceRefs] = Field(default_factory=dict)
    hosts: dict[ProjectKey, Host] = Field(default_factory=dict)
    multica_inventory: MulticaInventory | None = None
    repository_auth: dict[str, str] = Field(default_factory=dict)
    match: MatchRules | None = None


class ProjectsConfig(ConfigModel):
    global_defaults: ResourceRefs = Field(default_factory=ResourceRefs, alias='global')
    projects: dict[ProjectKey, Project]
    default_project: ProjectKey | None = None

    @model_validator(mode='after')
    def registry_rules(self):
        # Reuse POLA-213 cross-field validation without loading a Profile or
        # consulting providers. Preserve omitted fields for legacy semantics.
        try:
            _parse(self.model_dump(exclude_unset=True, by_alias=True))
        except (ValueError, TypeError):
            raise ValueError('Invalid project registry configuration.') from None
        return self

    def require_registered(self, repositories) -> None:
        """Check membership against the trusted registry's case-folded IDs."""
        if any(slug.casefold() not in repositories for project in self.projects.values()
               for slug in project.repositories.values()):
            raise ValueError('Project references an unregistered repository.')
