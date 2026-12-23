"""Daemon RPC v1 wire schemas and NDJSON codec; no transport or dispatch."""

import json
from math import isfinite
from typing import Annotated, Literal, TypeAlias, Union

from pydantic import (BaseModel, BeforeValidator, ConfigDict, Field, JsonValue, StringConstraints,
                      TypeAdapter, ValidationError, model_validator)

__all__ = [
    'ERRORS', 'MAX_FRAME_BYTES', 'PROTOCOL_VERSION', 'CallContext', 'Context', 'Error',
    'ErrorCode', 'ErrorResponse', 'HandshakeParams', 'HandshakeRequest', 'HandshakeResult',
    'HookDecision', 'HookEvent', 'HookEventRequest', 'HostForwardRequest', 'HostParams',
    'Identifier', 'InterceptDecision',
    'PassDecision', 'PromptDecision', 'ProtocolError', 'RPCRequest', 'RPCResult', 'Request',
    'RequestId', 'ResumeDecision', 'RunId', 'SuccessResponse', 'ToolHook', 'ToolListRequest',
    'ToolListResult', 'ToolName', 'ToolProxyParams', 'ToolProxyRequest', 'ToolProxyResult',
    'ToolSpec', 'TurnHook', 'Version', 'WireModel', 'decode_request', 'decode_response',
    'encode_frame', 'negotiate_version',
]

PROTOCOL_VERSION = 1
MAX_FRAME_BYTES = 1024 * 1024  # Includes the terminating LF.


class WireModel(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', hide_input_in_errors=True,
                              allow_inf_nan=False, revalidate_instances='always')


Identifier = Annotated[str, StringConstraints(min_length=1, max_length=512, pattern=r'^[^\s\x00-\x1f\x7f]+$')]
RunId = Annotated[str, StringConstraints(pattern=r'^[0-9a-f]{32}$')]
RequestId = Union[Identifier, Annotated[int, Field(ge=-(2**53 - 1), le=2**53 - 1)]]
Version = Annotated[int, Field(ge=1, le=2**31 - 1)]
ToolName = Annotated[str, StringConstraints(pattern=r'^[a-zA-Z0-9_-]{1,128}$')]


def _integer_literal(value):
    if type(value) is not int:
        raise ValueError('Expected an integer.')
    return value


class Context(WireModel):
    session_id: Identifier
    turn_id: Identifier
    run_id: RunId | None = None
    capability: Identifier | None = Field(default=None, repr=False)
    route: Identifier | None = Field(default=None, repr=False)


class CallContext(Context):
    call_id: Identifier


class HandshakeParams(WireModel):
    versions: Annotated[list[Version], Field(min_length=1, max_length=32)]


class HandshakeResult(WireModel):
    version: Annotated[Literal[1], BeforeValidator(_integer_literal)]


class TurnHook(Context):
    hook: Literal['pre_llm_call', 'post_llm_call']
    observe_only: bool = False


class ToolHook(CallContext):
    hook: Literal['pre_tool_call', 'post_tool_call']
    tool_name: ToolName
    observe_only: bool = False


HookEvent = Annotated[Union[TurnHook, ToolHook], Field(discriminator='hook')]


class PassDecision(WireModel):
    decision: Literal['pass']


class InterceptDecision(WireModel):
    decision: Literal['intercept']
    reason: Annotated[str, StringConstraints(min_length=1, max_length=2048)] = Field(repr=False)


class ResumeDecision(WireModel):
    decision: Literal['resume']
    continuation_id: Identifier


class PromptDecision(WireModel):
    decision: Literal['prompt']
    prompt: Annotated[str, StringConstraints(min_length=1, max_length=65536)] = Field(repr=False)


HookDecision = Annotated[Union[PassDecision, InterceptDecision, ResumeDecision, PromptDecision],
                         Field(discriminator='decision')]


class ToolSpec(WireModel):
    name: ToolName
    description: Annotated[str, StringConstraints(max_length=4096)]
    input_schema: dict[str, JsonValue] = Field(repr=False)


class ToolListResult(WireModel):
    tools: list[ToolSpec]


class ToolProxyParams(WireModel):
    context: CallContext
    name: ToolName
    arguments: dict[str, JsonValue] = Field(repr=False)


class ToolProxyResult(WireModel):
    output: JsonValue = Field(repr=False)


class HostParams(WireModel):
    """Private native-host ingress; public MCP and v1 context never carry this grant."""

    capability: Identifier = Field(repr=False)
    kind: Literal['hook', 'tool', 'guide', 'clarify', 'catalog']
    name: ToolName
    session_id: Identifier
    route: Identifier
    turn_id: Identifier | None = None
    call_id: Identifier | None = None
    submission: Identifier | None = None
    facts: dict[str, JsonValue] = Field(default_factory=dict, repr=False)


class Request(WireModel):
    jsonrpc: Literal['2.0']
    id: RequestId


class HandshakeRequest(Request):
    method: Literal['handshake']
    params: HandshakeParams


class HookEventRequest(Request):
    method: Literal['hook.event']
    params: HookEvent


class ToolListRequest(Request):
    method: Literal['tool.list']
    params: Context


class ToolProxyRequest(Request):
    method: Literal['tool.proxy']
    params: ToolProxyParams


class HostForwardRequest(Request):
    method: Literal['host.forward']
    params: HostParams


RPCRequest: TypeAlias = Annotated[
    Union[HandshakeRequest, HookEventRequest, ToolListRequest, ToolProxyRequest, HostForwardRequest],
    Field(discriminator='method'),
]
REQUEST = TypeAdapter(RPCRequest)


# Fixed public diagnostics. In particular, never echo input, exception text or stderr.
ERRORS = {
    -32700: 'Parse error',
    -32600: 'Invalid request',
    -32601: 'Method not found',
    -32602: 'Invalid params',
    -32603: 'Internal error',
    -32001: 'Handshake required',
    -32002: 'Unsupported protocol version',
    -32003: 'Daemon unavailable',
    -32004: 'Tool not allowed',
    -32005: 'Tool execution failed',
}
ErrorCode = Annotated[Literal[-32700, -32600, -32601, -32602, -32603, -32001, -32002, -32003, -32004, -32005],
                      BeforeValidator(_integer_literal)]


class Error(WireModel):
    code: ErrorCode
    message: str = Field(repr=False)

    @model_validator(mode='after')
    def fixed_message(self):
        if self.message != ERRORS[self.code]:
            raise ValueError('Invalid public error message.')
        return self


class ErrorResponse(WireModel):
    jsonrpc: Literal['2.0']
    id: RequestId | None
    error: Error

    @model_validator(mode='after')
    def require_correlation(self):
        if self.id is None and self.error.code not in (-32700, -32600):
            raise ValueError('Missing response correlation ID.')
        return self


class SuccessResponse(WireModel):
    jsonrpc: Literal['2.0']
    id: RequestId
    result: JsonValue = Field(repr=False)


RPCResult: TypeAlias = Union[HandshakeResult, HookDecision, ToolListResult, ToolProxyResult, ErrorResponse]
RESULT = {
    'handshake': TypeAdapter(HandshakeResult),
    'hook.event': TypeAdapter(HookDecision),
    'tool.list': TypeAdapter(ToolListResult),
    'tool.proxy': TypeAdapter(ToolProxyResult),
    'host.forward': TypeAdapter(ToolProxyResult),
}


class ProtocolError(ValueError):
    def __init__(self, code: ErrorCode, request_id: RequestId | None = None):
        self.code: ErrorCode = code
        self.request_id = request_id
        super().__init__(ERRORS[code])


def negotiate_version(params: HandshakeParams) -> HandshakeResult:
    """Only mutually supported versions may be selected (no implicit v0)."""
    if PROTOCOL_VERSION not in params.versions:
        raise ProtocolError(-32002)
    return HandshakeResult(version=PROTOCOL_VERSION)


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _reject_constant(_):
    raise ValueError


def _parse_float(text):
    value = float(text)
    if not isfinite(value):
        raise ValueError
    return value


def _decode(frame: bytes):
    if (not isinstance(frame, bytes) or not 1 < len(frame) <= MAX_FRAME_BYTES
            or not frame.endswith(b'\n') or b'\n' in frame[:-1] or b'\r' in frame):
        raise ProtocolError(-32700)
    try:
        value = json.loads(frame[:-1].decode('utf-8'), object_pairs_hook=_object,
                           parse_constant=_reject_constant, parse_float=_parse_float)
        # Reject lone UTF-16 surrogate escapes, including those in nested keys.
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode('utf-8')
        return value
    except (ValueError, RecursionError):
        pass
    raise ProtocolError(-32700)


def decode_request(frame: bytes) -> RPCRequest:
    body = _decode(frame)
    if not isinstance(body, dict) or set(body) != {'jsonrpc', 'id', 'method', 'params'}:
        raise ProtocolError(-32600)
    try:
        envelope = Request.model_validate({key: body[key] for key in ('jsonrpc', 'id')})
    except ValidationError:
        pass
    else:
        if not isinstance(body['method'], str):
            raise ProtocolError(-32600)
        if body['method'] not in RESULT:
            raise ProtocolError(-32601, envelope.id)
        try:
            return REQUEST.validate_python(body)
        except ValidationError:
            pass
        raise ProtocolError(-32602, envelope.id)
    raise ProtocolError(-32600)


def decode_response(frame: bytes, request: RPCRequest) -> RPCResult:
    """Check correlation and return the typed method result or error envelope."""
    body = _decode(frame)
    try:
        if isinstance(body, dict) and 'error' in body:
            response = ErrorResponse.model_validate(body)
            if response.id is not None and (type(response.id) is not type(request.id) or response.id != request.id):
                raise ValueError
            return response
        response = SuccessResponse.model_validate(body)
        if type(response.id) is not type(request.id) or response.id != request.id:
            raise ValueError
        result = RESULT[request.method].validate_python(response.result)
        if isinstance(request, HandshakeRequest) and (
                not isinstance(result, HandshakeResult) or result.version not in request.params.versions):
            raise ValueError
        if isinstance(request, HookEventRequest) and request.params.observe_only and not isinstance(result, PassDecision):
            raise ValueError
        return result
    except (ValueError, KeyError, AttributeError):
        pass
    raise ProtocolError(-32600)


def encode_frame(message: WireModel | dict) -> bytes:
    """Serialize an envelope to one frame; callers supply a validated message."""
    try:
        body = message.model_dump(mode='json', exclude_unset=True) if isinstance(message, WireModel) else message
        if not isinstance(body, dict):
            raise ValueError
        frame = json.dumps(body, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8') + b'\n'
        if len(frame) <= MAX_FRAME_BYTES:
            return frame
    except (ValueError, TypeError, RecursionError):
        pass
    raise ProtocolError(-32600)
