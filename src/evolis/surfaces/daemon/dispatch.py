"""Production handlers safe before a host has an authenticated Run binding."""

from evolis.contracts.rpc import (
    PROTOCOL_VERSION,
    ProtocolError,
    RPCRequest,
    ToolListRequest,
    ToolListResult,
    ToolProxyRequest,
    ToolProxyResult,
    ToolSpec,
    WireModel,
)

__all__ = ['ProductionDispatch']

_STATUS = 'evolis_daemon_status'


class ProductionDispatch:
    """Serve daemon health without granting workflow authority to IPC peers."""

    async def __call__(self, request: RPCRequest) -> WireModel:
        if isinstance(request, ToolListRequest):
            return ToolListResult(tools=[ToolSpec(
                name=_STATUS,
                description='Check whether the local Evolis daemon is responding.',
                input_schema={'type': 'object', 'properties': {}, 'additionalProperties': False},
            )])
        if not isinstance(request, ToolProxyRequest) or request.params.name != _STATUS:
            raise ProtocolError(-32004)
        if request.params.arguments:
            raise ProtocolError(-32602)
        return ToolProxyResult(output={'status': 'ready', 'rpc_version': PROTOCOL_VERSION})
