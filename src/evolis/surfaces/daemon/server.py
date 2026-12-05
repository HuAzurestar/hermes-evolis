"""Bounded local JSON-RPC v1 server. No host or tool grants are implicit."""

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable
from pathlib import Path

from evolis.contracts.rpc import (
    ERRORS,
    MAX_FRAME_BYTES,
    ErrorCode,
    HandshakeRequest,
    ProtocolError,
    RequestId,
    RPCRequest,
    WireModel,
    decode_request,
    decode_response,
    encode_frame,
    negotiate_version,
)

from .unix_socket import bind_listener, peer_uid

__all__ = ['Dispatch', 'UnixRPCServer']

Dispatch = Callable[[RPCRequest], Awaitable[WireModel]]
_LOG = logging.getLogger(__name__)


def _error(code: ErrorCode, request_id: RequestId | None) -> bytes:
    return encode_frame({'jsonrpc': '2.0', 'id': request_id, 'error': {'code': code, 'message': ERRORS[code]}})


class _Connection:
    def __init__(self, dispatch: Dispatch | None):
        self.dispatch = dispatch
        self.negotiated = False

    async def respond(self, frame: bytes) -> bytes:
        try:
            request = decode_request(frame)
        except ProtocolError as exc:
            return _error(exc.code, exc.request_id)
        try:
            return await self._handle(request)
        except ProtocolError as exc:
            return _error(exc.code, request.id)
        except Exception:
            # Never log payloads, exception text, or tool outputs.
            _LOG.warning('Local RPC handler failed')
            return _error(-32603, request.id)

    async def _handle(self, request: RPCRequest) -> bytes:
        if isinstance(request, HandshakeRequest):
            if self.negotiated:
                raise ProtocolError(-32602)
            result = negotiate_version(request.params)
            self.negotiated = True
        else:
            if not self.negotiated:
                raise ProtocolError(-32001)
            if self.dispatch is None:
                raise ProtocolError(-32004)
            result = await self.dispatch(request)
        try:
            response = encode_frame({'jsonrpc': '2.0', 'id': request.id, 'result': result.model_dump(mode='json')})
            decode_response(response, request)
        except (ValueError, AttributeError, TypeError):
            raise ProtocolError(-32603) from None
        return response


class UnixRPCServer:
    """Async context manager; an injected dispatcher owns tool authorization."""

    def __init__(self, path: Path, *, dispatch: Dispatch | None = None, max_clients: int = 32,
                 io_timeout: float = 60.0):
        if max_clients < 1 or io_timeout <= 0:
            raise ValueError('Invalid local RPC server limits')
        self.path = path.absolute()
        self.dispatch = dispatch
        self.max_clients = max_clients
        self.io_timeout = io_timeout
        self._clients: set[asyncio.Task[None]] = set()
        self._server: asyncio.AbstractServer | None = None
        self._closing = False

    async def __aenter__(self):
        if self._server is not None:
            raise RuntimeError('RPC server is already running')
        listener = bind_listener(self.path)
        self._closing = False
        try:
            self._server = await asyncio.start_unix_server(self._accept, sock=listener, limit=MAX_FRAME_BYTES - 1)
        except BaseException:
            listener.close()
            self.path.unlink(missing_ok=True)
            raise
        return self

    async def __aexit__(self, *_exc: object):
        if self._server is None:
            return
        self._closing = True
        self._server.close()
        try:
            # Close clients before wait_closed, which may wait for transports on newer Python.
            clients = tuple(self._clients)
            for task in clients:
                task.cancel()
            await asyncio.gather(*clients, return_exceptions=True)
            await self._server.wait_closed()
        finally:
            self.path.unlink(missing_ok=True)
            self._server = None

    def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._closing or len(self._clients) >= self.max_clients or not self._authenticated(writer):
            writer.close()
            return
        task = asyncio.create_task(self._serve(reader, writer))
        self._clients.add(task)
        task.add_done_callback(self._clients.discard)
        # Also close the transport if the task is cancelled before it first runs.
        task.add_done_callback(lambda _: writer.close())

    @staticmethod
    def _authenticated(writer: asyncio.StreamWriter) -> bool:
        peer = writer.get_extra_info('socket')
        try:
            return peer is not None and peer_uid(peer) == os.getuid()
        except OSError:
            return False

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        connection = _Connection(self.dispatch)
        try:
            while True:
                try:
                    frame = await asyncio.wait_for(reader.readuntil(b'\n'), self.io_timeout)
                except asyncio.LimitOverrunError:
                    writer.write(_error(-32700, None))
                    await asyncio.wait_for(writer.drain(), self.io_timeout)
                    return
                writer.write(await connection.respond(frame))
                await asyncio.wait_for(writer.drain(), self.io_timeout)
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, OSError):
            pass
        finally:
            writer.close()
