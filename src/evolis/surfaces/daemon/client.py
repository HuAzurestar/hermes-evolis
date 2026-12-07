"""Bounded, one-operation Unix client for the frozen daemon protocol."""

import os
import socket
import stat
from pathlib import Path
from time import monotonic
from typing import cast

from evolis.contracts.rpc import (
    MAX_FRAME_BYTES,
    PROTOCOL_VERSION,
    Context,
    ErrorResponse,
    HandshakeParams,
    HandshakeRequest,
    ProtocolError,
    RPCRequest,
    RPCResult,
    ToolListRequest,
    ToolListResult,
    ToolProxyParams,
    ToolProxyRequest,
    ToolProxyResult,
    decode_response,
    encode_frame,
)

from .unix_socket import peer_uid

__all__ = ['LocalRPCClient']

_SOCKET_MODE = 0o600
_HANDSHAKE = HandshakeRequest(jsonrpc='2.0', id=0, method='handshake',
                              params=HandshakeParams(versions=[PROTOCOL_VERSION]))


def _remaining(deadline: float) -> float:
    if (remaining := deadline - monotonic()) <= 0:
        raise TimeoutError
    return remaining


def _exchange(client: socket.socket, request: RPCRequest, deadline: float) -> RPCResult:
    client.settimeout(_remaining(deadline))
    client.sendall(encode_frame(request))
    frame = bytearray()
    while len(frame) < MAX_FRAME_BYTES:
        client.settimeout(_remaining(deadline))
        chunk = client.recv(min(8192, MAX_FRAME_BYTES - len(frame)))
        if not chunk:
            break
        frame.extend(chunk)
        if b'\n' in chunk:
            result = decode_response(bytes(frame), request)
            if isinstance(result, ErrorResponse):
                raise ProtocolError(result.error.code)
            return result
    raise ProtocolError(-32003)


def _check_endpoint(path: Path) -> None:
    directory, endpoint = path.parent.lstat(), path.lstat()
    if (not stat.S_ISDIR(directory.st_mode) or directory.st_mode & 0o077 or directory.st_uid != os.getuid()
            or not stat.S_ISSOCK(endpoint.st_mode) or stat.S_IMODE(endpoint.st_mode) != _SOCKET_MODE
            or endpoint.st_uid != os.getuid()):
        raise ProtocolError(-32004)


class LocalRPCClient:
    """One fresh negotiation per operation, with no resend after any failure."""

    def __init__(self, path: Path, *, timeout: float = 30.0):
        self.path = path
        self.timeout = timeout

    def _request(self, request: RPCRequest | None = None) -> RPCResult:
        deadline = monotonic() + self.timeout
        try:
            _check_endpoint(self.path)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(_remaining(deadline))
                client.connect(str(self.path))
                if peer_uid(client) != os.getuid():
                    raise ProtocolError(-32004)
                handshake = _exchange(client, _HANDSHAKE, deadline)
                return handshake if request is None else _exchange(client, request, deadline)
        except (OSError, NotImplementedError):
            raise ProtocolError(-32003) from None

    def probe(self) -> None:
        self._request()

    def list_tools(self, context: Context) -> ToolListResult:
        result = self._request(ToolListRequest(jsonrpc='2.0', id=1, method='tool.list', params=context))
        # The wire decoder validates the result against the request method.
        return cast('ToolListResult', result)

    def call_tool(self, params: ToolProxyParams) -> ToolProxyResult:
        result = self._request(ToolProxyRequest(jsonrpc='2.0', id=1, method='tool.proxy', params=params))
        return cast('ToolProxyResult', result)
