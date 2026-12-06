"""Safe System panel projection; no process execution or configuration mutation."""

from evolis.adapters.hermes.updates import package_version
from evolis.contracts.dashboard import ConfigIssue, PortStatus, SystemPanel
from evolis.surfaces.dashboard.dashboard_config import ConfiguredDashboardServer, DashboardConfigStatus

from .read_common import is_preview

__all__ = ['config_status', 'system']

_MAX_PORT = 65535


def config_status(views, dashboard: object) -> DashboardConfigStatus | None:
    if not is_preview(views) and isinstance(dashboard, ConfiguredDashboardServer):
        return dashboard.config_status(views.queries.root)
    return None


def system(views, dashboard):
    preview = is_preview(views)
    port = getattr(dashboard, 'server_port', None)
    ports = []
    if not preview and type(port) is int and 0 < port <= _MAX_PORT:
        ports.append(PortStatus(component='dashboard', port=port))
    config = config_status(views, dashboard)
    errors = [] if config is None or config.error is None else [ConfigIssue(component='dashboard', code=config.error)]
    return SystemPanel(
        profile=views.profile or views.queries.root.name,
        version=getattr(dashboard, 'running_version', None) or package_version(),
        access_mode='read_only_preview' if preview else 'local_operator',
        health='ok', daemon=None, subprocesses=[], ports=ports, config_errors=errors,
        restart_required=None if config is None else config.restart_required,
    )
