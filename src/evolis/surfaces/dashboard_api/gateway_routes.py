"""Bind Gateway history to the Dashboard's authorized Profile and validated filters."""

from evolis.contracts.dashboard_gateway import OPERATION_PATH, OPERATIONS_PATH, GatewayDetail, GatewayPage
from evolis.gateway import history
from evolis.surfaces.dashboard.dashboard_runs import RunViews

from .access import APIError

__all__ = ['register_gateway_routes']


def _list_operations(views: RunViews, _dashboard, params: dict) -> GatewayPage:
    root = views.queries.root
    return history.list_operations(root, views.profile or root.name, params['window_hours'], params.get('endpoint'))


def _get_operation(views: RunViews, _dashboard, params: dict) -> GatewayDetail:
    root = views.queries.root
    detail = history.get_operation(root, views.profile or root.name, params['window_hours'], params.get('endpoint'),
                                   params['operation_id'])
    if detail is None:
        raise APIError(404)
    return detail


def register_gateway_routes(router, prefix, read):
    for suffix, name, handler, model in (
        (OPERATIONS_PATH, 'listGatewayOperations', _list_operations, GatewayPage),
        (OPERATION_PATH, 'getGatewayOperation', _get_operation, GatewayDetail),
    ):
        path = prefix + suffix
        router.add_api_route(path, read(path, handler, model), methods=['GET'], operation_id=name)
