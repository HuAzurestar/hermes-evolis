"""Run the legacy HTML dispatcher behind ASGI, without a second listener."""

import asyncio
from http import HTTPStatus
from http.client import HTTPMessage
from io import BytesIO

from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect, Request
from starlette.types import Receive, Scope, Send

from evolis.surfaces.dashboard.dashboard import MAX_BODY_BYTES, DashboardHandler, DashboardServer
from evolis.surfaces.dashboard.dashboard_transport import post_body_size

__all__ = ['LegacyTransport']


class _TimedOutBody(BytesIO):
    def read(self, _size: int = -1, /) -> bytes:
        raise TimeoutError


class _CapturedHandler(DashboardHandler):
    """Supply request fields directly; leave routing and policy to the handler."""

    react_default = True

    def __init__(self, request: Request, server: DashboardServer, headers: HTTPMessage):
        # ASGI owns the connection and HTTP framing, so do not invoke the socket handler's initializer.
        self.server = server
        self.headers = headers
        self.command = request.method
        self.request_version = 'HTTP/' + request.scope.get('http_version', '1.1')
        path = request.scope.get('raw_path', request.scope['path'].encode('utf-8'))
        query = request.scope.get('query_string', b'')
        suffix = b'?' + query if query else b''
        target = (path + suffix).decode('latin-1')
        self.requestline = f'{self.command} {target} {self.request_version}'
        # Match BaseHTTPRequestHandler's normalization of an initial //.
        path = b'/' + path.lstrip(b'/') if path.startswith(b'//') else path
        self.path = (path + suffix).decode('latin-1')
        self.rfile = BytesIO()
        self.response_body = self.wfile = BytesIO()
        self.status_code = HTTPStatus.INTERNAL_SERVER_ERROR
        self.response_headers: list[tuple[bytes, bytes]] = []

    def send_response(self, code, message=None):
        del message  # ASGI only carries the status code, not the reason phrase.
        self.status_code = code

    def send_header(self, keyword, value):
        self.response_headers.append((keyword.lower().encode('latin-1'), value.encode('latin-1')))

    def end_headers(self):
        pass

    def dispatch(self) -> None:
        if self.command == 'GET':
            self.do_GET()
        elif self.command == 'POST':
            self.do_POST()
        else:
            self.send_error(HTTPStatus.NOT_IMPLEMENTED, 'Unsupported method')


async def _read_body(request: Request, size: int) -> BytesIO:
    body = BytesIO()
    async for chunk in request.stream():
        # A conforming HTTP server has already enforced Content-Length. Do not
        # buffer excess bytes even if a different ASGI server supplies them.
        remaining = size - body.tell()
        if len(chunk) > remaining:
            return BytesIO()
        body.write(chunk)
    body.seek(0)
    return body


class LegacyTransport:
    def __init__(self, dashboard: DashboardServer):
        self.dashboard = dashboard
        # The original HTTPServer dispatched serially. Keep that behavior for
        # legacy mutable state without holding up concurrent API/SSE requests.
        self.lock = asyncio.Lock()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] != 'http':
            await send({'type': 'websocket.close', 'code': 1008})
            return
        request = Request(scope, receive)
        headers = HTTPMessage()
        for name, value in request.headers.raw:
            headers[name.decode('ascii')] = value.decode('latin-1')
        handler = _CapturedHandler(request, self.dashboard, headers)
        if request.method == 'POST':
            size = post_body_size(headers, MAX_BODY_BYTES)
            if not isinstance(size, HTTPStatus) and size:
                try:
                    handler.rfile = await asyncio.wait_for(_read_body(request, size), timeout=handler.timeout)
                except ClientDisconnect:
                    return
                except asyncio.TimeoutError:
                    handler.rfile = _TimedOutBody()
        async with self.lock:
            await run_in_threadpool(handler.dispatch)
        await send({'type': 'http.response.start', 'status': handler.status_code, 'headers': handler.response_headers})
        await send({'type': 'http.response.body', 'body': handler.response_body.getvalue()})
