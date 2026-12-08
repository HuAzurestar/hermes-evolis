"""Expose saved integration status without reading credentials or contacting providers."""

from evolis.connectors.git.workspace import WorkspaceError
from evolis.connectors.multica.multica_integration import load_config
from evolis.contracts.dashboard_integrations import IntegrationStatus

from .access import APIError

__all__ = ['get_integrations']


def get_integrations(views, _dashboard, _params) -> IntegrationStatus:
    if not views.integrations_enabled:
        raise APIError(403)
    try:
        config = load_config(views.queries.root)
    except WorkspaceError as exc:
        raise APIError(503) from exc
    return IntegrationStatus(enabled=config['enabled'], default_connection=config['default_connection'],
                             connection_count=len(config['connections']))
