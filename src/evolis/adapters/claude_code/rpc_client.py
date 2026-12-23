"""Bounded one-event client for the frozen local RPC protocol."""

import os
import socket
import stat
from collections.abc import Callable
from pathlib import Path
from time import monotonic

from evolis.contracts.rpc import (
    MAX_FRAME_BYTES,
    PROTOCOL_VERSION,
    ErrorResponse,
    HandshakeParams,
    HandshakeRequest,
    HandshakeResult,
    HookDecision,
    HookEventRequest,
    InterceptDecision,
    PassDecision,
    PromptDecision,
    ProtocolError,
    ResumeDecision,
    RPCRequest,
    RPCResult,
    decode_response,
    encode_frame,
)

__all__ = ['DAEMON_UNAVAILABLE', 'PeerUID', 'send_event']

PeerUID = Callable[[socket.socket], int]

DAEMON_UNAVAILABLE = -32003
_SOCKET_MODE = 0o600


def _remaining(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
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
            return decode_response(bytes(frame), request)
    raise ProtocolError(DAEMON_UNAVAILABLE)


def _decision(client: socket.socket, event: HookEventRequest, deadline: float) -> HookDecision:
    # From the first send attempt a disconnect has an unknown outcome. Do not
    # expose it as a pre-delivery outage eligible for the observation spool.
    try:
        decision = _exchange(client, event, deadline)
    except OSError:
        raise ProtocolError(-32603) from None
    if isinstance(decision, ErrorResponse):
        raise ProtocolError(decision.error.code)
    if not isinstance(decision, (PassDecision, InterceptDecision, ResumeDecision, PromptDecision)):
        raise ProtocolError(-32603)
    return decision


def send_event(path: Path, event: HookEventRequest, *, timeout: float = 0.25,
               peer_uid: PeerUID | None = None) -> HookDecision:
    deadline = monotonic() + timeout
    if not hasattr(socket, 'AF_UNIX') or not hasattr(os, 'getuid'):
        raise ProtocolError(DAEMON_UNAVAILABLE)
    endpoint = path.lstat()
    parent = path.parent.lstat()
    if (not stat.S_ISSOCK(endpoint.st_mode) or stat.S_IMODE(endpoint.st_mode) != _SOCKET_MODE
            or not stat.S_ISDIR(parent.st_mode) or parent.st_mode & 0o077
            or endpoint.st_uid != os.getuid() or parent.st_uid != os.getuid()):
        raise ProtocolError(-32004)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(_remaining(deadline))
        client.connect(str(path))
        if peer_uid is not None and peer_uid(client) != os.getuid():
            raise ProtocolError(-32004)
        handshake = HandshakeRequest(jsonrpc='2.0', id=0, method='handshake',
                                     params=HandshakeParams(versions=[PROTOCOL_VERSION]))
        result = _exchange(client, handshake, deadline)
        if not isinstance(result, HandshakeResult):
            raise ProtocolError(DAEMON_UNAVAILABLE)
        return _decision(client, event, deadline)
