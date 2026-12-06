"""Opt-in v0.4 configuration contracts; existing runtime loaders are unchanged."""

from collections.abc import Mapping
from functools import reduce
from ipaddress import ip_address, ip_network
from operator import or_
import re
from typing import Annotated, Literal, TypeVar, get_args
from urllib.parse import urlsplit

from pydantic import (AfterValidator, BaseModel, ConfigDict, Field, GetPydanticSchema, StringConstraints,
                      ValidationInfo, field_validator, model_validator)

from ..core.config import project_context
from ..profile import DEFAULT_PROFILE

__all__ = [
    'DAEMON_CONFIG', 'PROJECTS_CONFIG', 'ConfigModel', 'DaemonConfig', 'DashboardConfig',
    'EvolisConfig', 'ResourceRefs', 'MatchRules', 'MulticaRoute', 'MulticaInventory',
    'PreviewPolicy', 'Host', 'Project', 'ProjectsConfig', 'resolve_config',
]

DAEMON_CONFIG = 'evolis.yaml'
PROJECTS_CONFIG = 'evolis/projects.yaml'
ProjectKey = Annotated[str, StringConstraints(pattern=r'^[a-z0-9][a-z0-9_-]{0,63}$')]
Port = Annotated[int, Field(ge=1, le=65535)]
Timeout = Annotated[int, Field(ge=1, le=120000)]
TailnetLogin = Annotated[str, StringConstraints(pattern=r'^[A-Za-z0-9_.+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$')]
BasePath = Annotated[str, StringConstraints(pattern=r'^(?:/[A-Za-z0-9_-]+)*$')]


def _nonblank(value: str) -> str:
    if not value.strip():
        raise ValueError('Expected a nonblank path.')
    return value


PathSetting = Annotated[str, StringConstraints(pattern=r'^[^\x00-\x1f\x7f]+$'), AfterValidator(_nonblank)]


def _non_null_schema(annotation, handler):
    choices = (option for option in get_args(annotation) if option is not type(None))
    return handler(reduce(or_, choices))


_T = TypeVar('_T')
# Omission reads as None in Python. On the wire there is only the non-null
# type; the unvalidated default is excluded before it reaches the serializer.
_Omittable = Annotated[_T | None, GetPydanticSchema(_non_null_schema)]


def _omitted_field():
    return Field(default_factory=lambda: None, exclude_if=lambda value: value is None)


class ConfigModel(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', hide_input_in_errors=True,
                              revalidate_instances='always')


class DaemonConfig(ConfigModel):
    connect_timeout_ms: Timeout = 500
    request_timeout_ms: Timeout = 5000


_OVERLAY = object()
_TAILNET_IPV4 = ip_network('100.64.0.0/10')
_TAILNET_HOSTNAME = re.compile(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.){2,}ts\.net')


class DashboardConfig(ConfigModel):
    listen_host: str = '127.0.0.1'
    listen_port: Annotated[int, Field(ge=0, le=65535)] = 8765
    exposure_mode: Literal['local', 'tailscale_serve', 'tailscale_direct'] = 'local'
    public_origin: str | None = None
    base_path: BasePath = ''
    allow_tailscale_users: list[TailnetLogin] = Field(default_factory=list)

    @field_validator('listen_host')
    @classmethod
    def _validate_host(cls, host: str) -> str:
        if host != 'localhost':
            try:
                ip_address(host)
            except ValueError:
                raise ValueError('Expected localhost or a numeric listen address.') from None
        return host

    @field_validator('public_origin')
    @classmethod
    def _validate_origin(cls, origin: str | None) -> str | None:
        if origin is not None:
            try:
                parsed = urlsplit(origin)
                port = parsed.port
                if (parsed.scheme == 'https' and port not in (None, 0, 443) and parsed.hostname
                        and _TAILNET_HOSTNAME.fullmatch(parsed.hostname)
                        and origin == f'https://{parsed.hostname}:{port}'):
                    return origin
            except ValueError:
                pass
            raise ValueError('Expected an HTTPS tailnet origin on a dedicated port other than 443.')
        return origin

    @field_validator('allow_tailscale_users')
    @classmethod
    def _validate_users(cls, users: list[str]) -> list[str]:
        if len(users) != len(set(users)):
            raise ValueError('Tailnet logins must be unique.')
        return users

    @model_validator(mode='after')
    def _validate_exposure(self, info: ValidationInfo):
        if info.context is _OVERLAY:
            return self
        if self.listen_host != 'localhost':
            address = ip_address(self.listen_host)
            if not address.is_loopback and not (
                    self.exposure_mode == 'tailscale_direct' and address in _TAILNET_IPV4):
                raise ValueError('Expected loopback or, in direct mode, a tailnet IPv4 listen address.')
        if self.exposure_mode == 'local':
            if self.public_origin is not None or self.base_path or self.allow_tailscale_users:
                raise ValueError('Remote preview settings require a Tailscale exposure mode.')
        elif not self.public_origin or not self.allow_tailscale_users:
            raise ValueError('Tailscale exposure requires an HTTPS origin and an explicit login allowlist.')
        return self


class EvolisConfig(ConfigModel):
    profile: ProjectKey = DEFAULT_PROFILE
    hermes_python: PathSetting | None = None
    hermes_tui_dir: PathSetting | None = None
    dashboard: DashboardConfig = Field(default_factory=DashboardConfig)
    allow_local_cli_wake: bool = False
    secret_allow_keyfile: bool = False
    daemon: DaemonConfig = Field(default_factory=DaemonConfig)


def _env_int(value):
    if not value.isascii() or not value.isdecimal() or len(value) > 6:
        raise ValueError
    return int(value)


def _env_bool(value):
    return {'0': False, '1': True}[value]


_ENV = {
    'EVOLIS_PROFILE': (('profile',), str),
    'HERMES_PYTHON': (('hermes_python',), str),
    'HERMES_TUI_DIR': (('hermes_tui_dir',), str),
    'EVOLIS_ALLOW_LOCAL_CLI_WAKE': (('allow_local_cli_wake',), _env_bool),
    'EVOLIS_SECRET_ALLOW_KEYFILE': (('secret_allow_keyfile',), _env_bool),
    'EVOLIS_DASHBOARD_LISTEN_HOST': (('dashboard', 'listen_host'), str),
    'EVOLIS_DASHBOARD_LISTEN_PORT': (('dashboard', 'listen_port'), _env_int),
    'EVOLIS_DASHBOARD_EXPOSURE_MODE': (('dashboard', 'exposure_mode'), str),
    'EVOLIS_DASHBOARD_PUBLIC_ORIGIN': (('dashboard', 'public_origin'), str),
    'EVOLIS_DASHBOARD_BASE_PATH': (('dashboard', 'base_path'), str),
    'EVOLIS_DASHBOARD_ALLOW_TAILSCALE_USERS': (('dashboard', 'allow_tailscale_users'), lambda v: v.split(',') if v else []),
    'EVOLIS_DAEMON_CONNECT_TIMEOUT_MS': (('daemon', 'connect_timeout_ms'), _env_int),
    'EVOLIS_DAEMON_REQUEST_TIMEOUT_MS': (('daemon', 'request_timeout_ms'), _env_int),
}


def resolve_config(*, yaml=None, env=None, cli=None) -> EvolisConfig:
    """Resolve explicit inputs without reading files, argv or ambient environment."""
    if env is not None and not isinstance(env, Mapping):
        raise ValueError('Expected an environment mapping.')
    env_values = {}
    for name, (path, convert) in _ENV.items():
        if env is None or name not in env:
            continue
        try:
            raw = env[name]
            if not isinstance(raw, str):
                raise ValueError
            value = convert(raw)
        except (KeyError, ValueError):
            raise ValueError(f'Invalid environment override for {name}.') from None
        if len(path) == 1:
            env_values[path[0]] = value
        else:
            env_values.setdefault(path[0], {})[path[1]] = value

    # Preserve the original daemon-only CLI mapping as shorthand.
    if isinstance(cli, DaemonConfig) or (isinstance(cli, Mapping) and cli.keys() <= DaemonConfig.model_fields.keys()):
        cli = {'daemon': cli}
    resolved = {}
    for source in (yaml, env_values, cli):
        if source is None:
            continue
        supplied = EvolisConfig.model_validate(source, context=_OVERLAY).model_dump(exclude_unset=True)
        for key, value in supplied.items():
            if key in ('dashboard', 'daemon'):
                resolved.setdefault(key, {}).update(value)
            else:
                resolved[key] = value
    return EvolisConfig.model_validate(resolved)


class ResourceRefs(ConfigModel):
    repositories: _Omittable[ProjectKey] = _omitted_field()
    collaboration: _Omittable[ProjectKey] = _omitted_field()
    trackers: _Omittable[ProjectKey] = _omitted_field()
    hosts: _Omittable[ProjectKey] = _omitted_field()


class MatchRules(ConfigModel):
    multica_project_id: _Omittable[str | list[str]] = _omitted_field()
    issue_prefix: _Omittable[str | list[str]] = _omitted_field()
    title_prefix: _Omittable[str | list[str]] = _omitted_field()
    label: _Omittable[str | list[str]] = _omitted_field()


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
    path_prefix: _Omittable[str] = _omitted_field()


class Host(ConfigModel):
    platform: Literal['macos', 'windows', 'linux']
    capabilities: list[ProjectKey] = Field(default_factory=list)
    preview: _Omittable[PreviewPolicy] = _omitted_field()


class Project(ConfigModel):
    repositories: Annotated[dict[ProjectKey, str], Field(min_length=1)]
    defaults: ResourceRefs = Field(default_factory=ResourceRefs)
    multica: list[MulticaRoute] = Field(default_factory=list)
    workflow_configs: dict[ProjectKey, ResourceRefs] = Field(default_factory=dict)
    hosts: dict[ProjectKey, Host] = Field(default_factory=dict)
    multica_inventory: _Omittable[MulticaInventory] = _omitted_field()
    repository_auth: dict[str, str] = Field(default_factory=dict)
    match: _Omittable[MatchRules] = _omitted_field()


class ProjectsConfig(ConfigModel):
    global_defaults: ResourceRefs = Field(default_factory=ResourceRefs, alias='global')
    projects: dict[ProjectKey, Project]
    default_project: _Omittable[ProjectKey] = _omitted_field()

    @model_validator(mode='after')
    def registry_rules(self):
        # Reuse POLA-213 cross-field validation without loading a Profile or
        # consulting providers. Preserve omitted fields for legacy semantics.
        try:
            project_context.validate_project_registry(self.model_dump(exclude_unset=True, by_alias=True))
        except (ValueError, TypeError):
            raise ValueError('Invalid project registry configuration.') from None
        return self

    def require_registered(self, repositories: Mapping[str, object]) -> None:
        """Check membership against the trusted registry's case-folded IDs."""
        if any(slug.casefold() not in repositories for project in self.projects.values()
               for slug in project.repositories.values()):
            raise ValueError('Project references an unregistered repository.')
