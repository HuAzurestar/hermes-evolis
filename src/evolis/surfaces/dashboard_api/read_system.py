"""Safe System panel projection; no process execution or configuration mutation."""

from evolis.adapters.hermes.updates import package_version
from evolis.contracts.dashboard import PortStatus, SystemPanel

from .read_common import is_preview

__all__ = ['system']

_MAX_PORT = 65535


def system(views, dashboard):
    preview = is_preview(views)
    port = getattr(dashboard, 'server_port', None)
    ports = []
    if not preview and type(port) is int and 0 < port <= _MAX_PORT:
        ports.append(PortStatus(component='dashboard', port=port))
    return SystemPanel(
        profile=views.profile or views.queries.root.name,
        version=getattr(dashboard, 'running_version', None) or package_version(),
        access_mode='read_only_preview' if preview else 'local_operator',
        health='ok', daemon=None, subprocesses=[], ports=ports, config_errors=[], restart_required=None,
    )
