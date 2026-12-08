"""FastAPI entry point for the loopback Dashboard listener."""

from asyncio import Event
from http import HTTPStatus

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from evolis.contracts.dashboard import openapi_document, openapi_json
from evolis.surfaces.dashboard.dashboard import DashboardServer

from .access import APIError, authorize, error_response
from .legacy_transport import LegacyTransport
from .release_notice import ReleaseNoticeCache
from .routes import router

__all__ = ['create_app']

_OPENAPI_PATH = '/openapi.json'
_API_PREFIX = '/api/v1'
_API_HEADERS = {
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
    'Content-Security-Policy': "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
}


def _api_path(path: str) -> bool:
    return path in (_OPENAPI_PATH, _API_PREFIX) or path.startswith(_API_PREFIX + '/')


class _APIBoundary:
    """Apply safe errors and response headers without buffering streams."""

    def __init__(self, app: ASGIApp, dashboard: DashboardServer):
        self.app = app
        self.dashboard = dashboard

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] == 'http' and _api_path(scope['path']):
            await self._serve_api(scope, receive, send)
        else:
            await self.app(scope, receive, send)

    async def _serve_api(self, scope: Scope, receive: Receive, send: Send) -> None:
        started = False
        finished = False

        async def protected_send(message: Message) -> None:
            nonlocal started, finished
            if message['type'] == 'http.response.start':
                headers = MutableHeaders(scope=message)
                for name, value in _API_HEADERS.items():
                    headers[name] = value
                started = True
            elif message['type'] == 'http.response.body':
                finished = not message.get('more_body', False)
            await send(message)

        async def fail(status: int) -> None:
            if not started:
                await error_response(status)(scope, receive, protected_send)
            elif not finished:
                await protected_send({'type': 'http.response.body', 'body': b''})

        try:
            authorize(Request(scope), self.dashboard, write=False)
            await self.app(scope, receive, protected_send)
        except APIError as exc:
            await fail(exc.status)
        except Exception:
            # Exception strings and tracebacks may contain private data. An
            # already-open stream cannot change status; close it for refetch.
            await fail(500)


async def _invalid_request(_request: Request, _exc: Exception) -> Response:
    return error_response(400)


async def _http_error(_request: Request, exc: Exception) -> Response:
    if not isinstance(exc, HTTPException):
        return error_response(500)
    if exc.status_code == HTTPStatus.METHOD_NOT_ALLOWED:
        response = error_response(400)
        response.status_code = exc.status_code
        if exc.headers and 'Allow' in exc.headers:
            response.headers['Allow'] = exc.headers['Allow']
        return response
    return error_response(exc.status_code)


async def _openapi() -> Response:
    return Response(openapi_json(), media_type='application/json')


def create_app(dashboard: DashboardServer) -> FastAPI:
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, redirect_slashes=False)
    app.state.dashboard = dashboard
    app.state.stream_shutdown = Event()
    app.state.release_notice = ReleaseNoticeCache(dashboard.running_version)
    app.openapi = openapi_document
    app.add_api_route(_OPENAPI_PATH, _openapi, methods=['GET'], include_in_schema=False)
    app.include_router(router)
    app.add_exception_handler(RequestValidationError, _invalid_request)
    app.add_exception_handler(HTTPException, _http_error)
    app.add_middleware(_APIBoundary, dashboard=dashboard)
    legacy = LegacyTransport(dashboard)

    async def fallback(scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] == 'http' and _api_path(scope['path']):
            await error_response(404)(scope, receive, send)
        else:
            await legacy(scope, receive, send)

    app.router.default = fallback
    return app
