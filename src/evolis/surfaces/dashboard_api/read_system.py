"""Safe System panel projection; no process execution or configuration mutation."""

from datetime import datetime
from importlib import import_module

from evolis.adapters.hermes.updates import package_version
from evolis.contracts.dashboard import ConfigIssue, DaemonStatus, PortStatus, SystemPanel
from evolis.surfaces.dashboard.dashboard_config import ConfiguredDashboardServer, DashboardConfigStatus

from .read_common import is_preview

__all__ = ['config_status', 'system']

_MAX_PORT = 65535


def _hook_summary(dashboard, *, preview: bool) -> tuple[int | None, datetime | None, int | None]:
    events = None if preview else getattr(dashboard, 'events', None)
    if events is None:
        return None, None, None
    buffered = len(events)
    last = events[-1] if buffered else None
    return buffered, None if last is None else last.received_at, None if last is None else last.body_bytes


def config_status(views, dashboard: object) -> DashboardConfigStatus | None:
    if not is_preview(views) and isinstance(dashboard, ConfiguredDashboardServer):
        return dashboard.config_status(views.queries.root)
    return None


def _daemon(root) -> DaemonStatus:
    # Keep offline previews and platforms without the Unix lifecycle importable.
    try:
        lifecycle = import_module('evolis.surfaces.daemon.lifecycle')
        sample = lifecycle.daemon_sample(root)
    except (ImportError, OSError, RuntimeError, ValueError):
        return DaemonStatus(state='unavailable', version=None)
    return DaemonStatus(state=sample.state, version=sample.version)


def system(views, dashboard):
    preview = is_preview(views)
    port = getattr(dashboard, 'server_port', None)
    ports = []
    if not preview and type(port) is int and 0 < port <= _MAX_PORT:
        ports.append(PortStatus(component='dashboard', port=port))
    config = config_status(views, dashboard)
    errors = [] if config is None or config.error is None else [ConfigIssue(component='dashboard', code=config.error)]
    buffered, received_at, body_bytes = _hook_summary(dashboard, preview=preview)
    version = getattr(dashboard, 'running_version', None) or package_version()
    daemon = None if preview else _daemon(views.queries.root)
    if daemon is None or daemon.state == 'unavailable':
        health = 'unavailable'
    elif errors or daemon.state != 'running' or daemon.version != version:
        health = 'degraded'
    else:
        health = 'ok'
    return SystemPanel(
        profile=views.profile or views.queries.root.name,
        version=version,
        access_mode='read_only_preview' if preview else 'local_operator',
        health=health, daemon=daemon, subprocesses=[], ports=ports, config_errors=errors,
        restart_required=None if config is None else config.restart_required,
        restart_supported=not preview and callable(getattr(views, 'restart_supervisor', None)),
        hook_events_buffered=buffered, hook_last_received_at=received_at, hook_last_body_bytes=body_bytes,
    )
