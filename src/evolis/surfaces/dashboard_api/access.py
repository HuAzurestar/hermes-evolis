"""Loopback and browser policy for the versioned Dashboard API."""

from hmac import compare_digest

from fastapi import Request
from starlette.responses import JSONResponse

from evolis.contracts.dashboard import Error
from evolis.core.query import QueryNotFound
from evolis.surfaces.dashboard.dashboard import HOST
from evolis.surfaces.dashboard.dashboard_runs import ProfileViews, RunViews

__all__ = ['APIError', 'authorize', 'error_response', 'profile_views']

_MESSAGES = {
    400: ('bad_request', 'Invalid input, query or cursor.'),
    403: ('forbidden', 'Request is outside the allowed origin, mode or operator scope.'),
    404: ('not_found', 'Profile or resource not found.'),
    409: ('conflict', 'The requested action conflicts with current state.'),
    413: ('payload_too_large', 'Request body is too large.'),
    415: ('unsupported_media_type', 'Expected application/json.'),
    500: ('internal_error', 'Unexpected server error.'),
    503: ('unavailable', 'Required local service unavailable.'),
}


class APIError(Exception):
    def __init__(self, status: int):
        super().__init__(status)
        self.status = status


def error_response(status: int) -> JSONResponse:
    code, message = _MESSAGES[status]
    return JSONResponse(Error.model_validate({'code': code, 'message': message}).model_dump(), status_code=status)


def _matches(request: Request, name: str, secret: str) -> bool:
    headers = request.headers.getlist(name)
    return bool(secret and len(headers) == 1 and headers[0].isascii() and compare_digest(headers[0], secret))


def authorize(request: Request, dashboard, *, write: bool, allow_direct: bool = False) -> None:
    """A proxy token changes the trusted origin, never the allowed listener."""
    headers = request.headers
    if request.client is None or request.client.host != HOST or headers.getlist('host') != [dashboard.authority]:
        raise APIError(403)
    proxied = _matches(request, 'x-evolis-operator-proxy', dashboard.operator_proxy_token)
    if 'x-evolis-operator-proxy' in headers and not proxied:
        raise APIError(403)
    if ('tailscale-funnel-request' in headers or 'proxy-authorization' in headers
            or not proxied and any(name in headers for name in ('authorization', 'cookie'))):
        raise APIError(403)
    origin = dashboard.public_action_origin if proxied else dashboard.url
    origins = headers.getlist('origin')
    sites = headers.getlist('sec-fetch-site')
    if origins not in ([], [origin]) or sites not in ([], ['same-origin'], ['none']):
        raise APIError(403)
    if write:
        _authorize_write(request, dashboard, origin, proxied=proxied, allow_direct=allow_direct)


def _authorize_write(request: Request, dashboard, origin: str, *, proxied: bool, allow_direct: bool) -> None:
    sites = request.headers.getlist('sec-fetch-site')
    token = dashboard.run_action_token if proxied else dashboard.direct_action_token if allow_direct else ''
    if (request.headers.getlist('origin') != [origin] or sites not in ([], ['same-origin'])
            or not _matches(request, 'x-evolis-csrf', token)):
        raise APIError(403)


def profile_views(dashboard, profile: str, *, write: bool) -> RunViews:
    views = dashboard.run_views
    if isinstance(views, ProfileViews):
        return views.resolve(f'/p/{profile}/runs')[0]
    if (isinstance(views, RunViews) and not write and not views.platform_preview
            and profile == (views.profile or views.queries.root.name)):
        return views
    raise QueryNotFound('Unknown Dashboard Profile')
