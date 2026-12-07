"""Minimal MCP stdio server that delegates discovery and invocation to daemon RPC."""

import json
from typing import BinaryIO, Protocol
from uuid import uuid4

from pydantic import ValidationError

from evolis.contracts.rpc import (
    MAX_FRAME_BYTES,
    CallContext,
    Context,
    ProtocolError,
    ToolListResult,
    ToolProxyParams,
    ToolProxyResult,
    encode_frame,
)

__all__ = ['ToolRPC', 'serve_stdio']

_VERSIONS = ('2025-11-25', '2025-06-18', '2025-03-26', '2024-11-05')
_MAX_ID_LENGTH = 512
_MAX_INTEGER_ID = 2**53 - 1
_TOOL_FAILED = -32005


class ToolRPC(Protocol):
    def list_tools(self, context: Context) -> ToolListResult: ...

    def call_tool(self, params: ToolProxyParams) -> ToolProxyResult: ...


class _MCPError(ValueError):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _read(stream: BinaryIO) -> bytes:
    message = stream.readline(MAX_FRAME_BYTES + 1)
    if message and not message.endswith(b'\n'):
        # Drain an oversized line without holding it, allowing the next frame to proceed.
        while (tail := stream.readline(MAX_FRAME_BYTES + 1)) and not tail.endswith(b'\n'):
            pass
    return message


def _decode(frame: bytes) -> object:
    if len(frame) > MAX_FRAME_BYTES or not frame.endswith(b'\n'):
        raise _MCPError(-32700, 'Parse error')
    try:
        body = json.loads(frame.decode('utf-8'), object_pairs_hook=_object)
        # No non-finite JSON, including overflowing exponents, or lone surrogates.
        json.dumps(body, ensure_ascii=False, allow_nan=False).encode('utf-8')
        return body
    except (ValueError, RecursionError):
        raise _MCPError(-32700, 'Parse error') from None


def _valid_id(value: object) -> bool:
    return ((isinstance(value, str) and len(value) <= _MAX_ID_LENGTH)
            or (type(value) is int and abs(value) <= _MAX_INTEGER_ID))


def _error(request_id: object, code: int, message: str) -> dict:
    return {'jsonrpc': '2.0', 'id': request_id, 'error': {'code': code, 'message': message}}


class _Proxy:
    def __init__(self, rpc: ToolRPC):
        self.rpc = rpc
        self.session = f'mcp-{uuid4().hex}'
        self.phase = 'new'
        self.handlers = {'initialize': self.initialize, 'ping': self.ping,
                         'tools/list': self.list_tools, 'tools/call': self.call_tool}

    def respond(self, frame: bytes) -> dict | None:
        request_id = None
        try:
            body = _decode(frame)
            if (not isinstance(body, dict) or body.get('jsonrpc') != '2.0'
                    or not isinstance(body.get('method'), str)):
                raise _MCPError(-32600, 'Invalid request')
            if 'id' not in body:
                if body['method'] == 'notifications/initialized' and self.phase == 'initializing':
                    self.phase = 'ready'
                return None
            if not _valid_id(body['id']):
                raise _MCPError(-32600, 'Invalid request')
            request_id = body['id']
            result = self.dispatch(body['method'], body.get('params', {}))
        except (_MCPError, ProtocolError) as exc:
            return _error(request_id, exc.code, str(exc))
        except ValidationError:
            return _error(request_id, -32602, 'Invalid params')
        return {'jsonrpc': '2.0', 'id': request_id, 'result': result}

    def dispatch(self, method: str, params: object) -> dict:
        handler = self.handlers.get(method)
        if handler is None:
            raise _MCPError(-32601, 'Method not found')
        if self.phase != 'ready' and method not in {'initialize', 'ping'}:
            raise _MCPError(-32002, 'MCP session is not initialized')
        if not isinstance(params, dict):
            raise _MCPError(-32602, 'Invalid params')
        return handler(params)

    def initialize(self, params: dict) -> dict:
        version = params.get('protocolVersion')
        if (self.phase != 'new' or not isinstance(version, str) or not version
                or not isinstance(params.get('capabilities'), dict) or not isinstance(params.get('clientInfo'), dict)):
            raise _MCPError(-32602, 'Invalid params')
        self.phase = 'initializing'
        return {'protocolVersion': version if version in _VERSIONS else _VERSIONS[0],
                'capabilities': {'tools': {}}, 'serverInfo': {'name': 'evolis', 'version': '1'}}

    @staticmethod
    def ping(_params: dict) -> dict:
        return {}

    def list_tools(self, params: dict) -> dict:
        if params.keys() - {'_meta'}:
            raise _MCPError(-32602, 'Invalid params')
        # These IDs correlate transport messages; they do not assert a host binding or a Run.
        context = Context(session_id=self.session, turn_id=uuid4().hex)
        return {'tools': [tool.model_dump(mode='json', exclude={'input_schema'}) | {'inputSchema': tool.input_schema}
                          for tool in self.rpc.list_tools(context).tools]}

    def call_tool(self, params: dict) -> dict:
        arguments, name = params.get('arguments', {}), params.get('name')
        if (not isinstance(name, str) or not isinstance(arguments, dict)
                or params.keys() - {'name', 'arguments', '_meta'}):
            raise _MCPError(-32602, 'Invalid params')
        context = CallContext(session_id=self.session, turn_id=uuid4().hex, call_id=uuid4().hex)
        try:
            result = self.rpc.call_tool(ToolProxyParams(context=context, name=name, arguments=arguments))
        except ProtocolError as exc:
            if exc.code != _TOOL_FAILED:
                raise
            return {'isError': True, 'content': [{'type': 'text', 'text': str(exc)}]}
        return {'content': [{'type': 'text', 'text': json.dumps(result.output, ensure_ascii=False)}]}


def serve_stdio(rpc: ToolRPC, incoming: BinaryIO, outgoing: BinaryIO) -> None:
    proxy = _Proxy(rpc)
    while frame := _read(incoming):
        if (response := proxy.respond(frame)) is not None:
            try:
                wire = encode_frame(response)
            except ProtocolError:
                wire = encode_frame(_error(response['id'], -32603, 'Response exceeds the stdio frame limit'))
            outgoing.write(wire)
            outgoing.flush()
