"""Expose saved integration status without reading credentials or contacting providers."""

from evolis.connectors.git.workspace import WorkspaceError
from evolis.connectors.multica import multica_integration
from evolis.contracts.dashboard_integrations import IntegrationConfiguration, IntegrationStatus
from evolis.surfaces.dashboard.dashboard_multica import integration_config_document, save_integration_document

from .access import APIError

__all__ = ['get_integrations', 'get_configuration', 'save_configuration']


_SETTINGS_LIMIT = 16000


def get_integrations(views, _dashboard, _params) -> IntegrationStatus:
    if not views.integrations_enabled:
        raise APIError(403)
    try:
        config = multica_integration.load_config(views.queries.root)
    except WorkspaceError as exc:
        raise APIError(503) from exc
    return IntegrationStatus(enabled=config['enabled'], default_connection=config['default_connection'],
                             connection_count=len(config['connections']))


def get_configuration(views, _dashboard, _params):
    if not views.integrations_enabled:
        raise APIError(403)
    try:
        revision, encoded = integration_config_document(multica_integration, views.queries.root)
        return IntegrationConfiguration(revision=revision, settings_json=encoded)
    except ValueError as exc:
        raise APIError(503) from exc


def save_configuration(views, _dashboard, _params, body):
    if not views.integrations_enabled:
        raise APIError(403)
    if len(body.settings_json.encode()) > _SETTINGS_LIMIT:
        raise APIError(400)
    result = save_integration_document(multica_integration, views.queries.root, body.revision, body.settings_json)
    if result is None:
        raise APIError(409)
    return IntegrationConfiguration(revision=result[0], settings_json=result[1])
