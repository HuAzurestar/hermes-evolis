"""Production RPC dispatcher. A transport identifier is not a Hermes grant."""

import asyncio
from pathlib import Path
from threading import Event, Lock, Thread

from evolis.contracts.rpc import (
    PROTOCOL_VERSION,
    Context,
    HookEventRequest,
    HostForwardRequest,
    HostParams,
    InterceptDecision,
    PassDecision,
    PromptDecision,
    ProtocolError,
    RPCRequest,
    ToolHook,
    ToolListRequest,
    ToolListResult,
    ToolProxyRequest,
    ToolProxyResult,
    ToolSpec,
    WireModel,
)
from evolis.core.config.snapshot import ConfigError
from evolis.gateway.daemon_history import DaemonHistory
from evolis.gateway.daemon_receipts import IngressFence

from .business import Business

__all__ = ['ProductionDispatch']

_STATUS = 'evolis_daemon_status'
_HEALTH = ToolSpec(name=_STATUS, description='Check whether the local Evolis daemon is responding.',
                   input_schema={'type': 'object', 'properties': {}, 'additionalProperties': False})
_READ = {'evolis_list', 'evolis_multica_read', 'evolis_issue_search'}


def _native(request: HookEventRequest | ToolProxyRequest) -> HostParams | None:
    context: Context
    facts: dict
    if isinstance(request, ToolProxyRequest):
        context = request.params.context
        name, facts = request.params.name, request.params.arguments
        call_id = request.params.context.call_id
    else:
        context = request.params
        name = request.params.hook
        facts = {'tool_name': context.tool_name} if isinstance(context, ToolHook) else {}
        call_id = context.call_id if isinstance(context, ToolHook) else None
    if not context.capability or not context.route:
        return None
    return HostParams(kind='tool' if isinstance(request, ToolProxyRequest) else 'hook', name=name,
                      capability=context.capability, session_id=context.session_id, route=context.route,
                      turn_id=context.turn_id, call_id=call_id, facts=facts)


def _decision(value) -> WireModel:
    if isinstance(value, dict):
        if value.get('action') == 'block':
            return InterceptDecision(decision='intercept', reason=value['message'])
        if value.get('context'):
            return PromptDecision(decision='prompt', prompt=value['context'])
    return PassDecision(decision='pass')


class ProductionDispatch:
    """One registry and worker per Profile; rootless listeners are diagnostic only."""

    def __init__(self, root: Path | None = None):
        self.root = root
        self.business: Business | None = None
        self.stop = Event()
        self.retry: Thread | None = None
        self.history = DaemonHistory(root) if root else None
        self.fence = IngressFence(root) if root else None
        self.lock = Lock()
        self.closed = False

    def start(self) -> None:
        if self.history and not self.activate():
            # Keep diagnostics online during a failed first config load. Do
            # not take the lease or register tools against default settings.
            self.history.start(False)
            self.retry = Thread(target=self.recover_config, daemon=True, name='evolis-config-retry')
            self.retry.start()

    def activate(self) -> bool:
        if not self.root or not self.history:
            return False
        try:
            business = Business(self.root)
        except ConfigError:
            return False
        try:
            self.history.start(business.start())
        except BaseException:
            business.close()
            raise
        self.business = business
        return True

    def recover_config(self) -> None:
        while not self.stop.wait(2):
            with self.lock:
                if self.stop.is_set() or self.activate():
                    return

    def close(self) -> None:
        self.stop.set()
        if self.retry:
            self.retry.join()
        with self.lock:
            self.closed = True
            if self.business:
                self.business.close()
            if self.history:
                self.history.close()

    async def __call__(self, request: RPCRequest) -> WireModel:
        if isinstance(request, ToolListRequest):
            return ToolListResult(tools=[_HEALTH, *(self.business.specs() if self.business else [])])
        if isinstance(request, ToolProxyRequest) and request.params.name == _STATUS:
            if request.params.arguments:
                raise ProtocolError(-32602)
            return ToolProxyResult(output={'status': 'ready', 'rpc_version': PROTOCOL_VERSION})
        if not isinstance(request, (ToolProxyRequest, HookEventRequest, HostForwardRequest)):
            raise ProtocolError(-32004)
        return await asyncio.to_thread(self.dispatch, request)

    def dispatch(self, request: ToolProxyRequest | HookEventRequest | HostForwardRequest) -> WireModel:
        with self.lock:
            if self.closed or not self.business or not self.history:
                raise ProtocolError(-32004)
            call = request.params if isinstance(request, HostForwardRequest) else _native(request)
            name = request.params.hook if isinstance(request, HookEventRequest) else request.params.name
            trusted = call and self.business.owner and self.business.channel.authorized(call.capability)
            run_id = self.business.current_run(call.session_id) if trusted and call and call.kind != 'catalog' else None
            method = request.method
            if call and call.kind in ('hook', 'tool'):
                method = 'hook.event' if call.kind == 'hook' else 'tool.proxy'
            token = self.history.begin(method, name, run_id)
            outcome = 'unknown'
            try:
                result = self.authorized(request, call, run_id) if call and trusted else self.public(request)
                outcome = 'error' if (isinstance(result, ToolProxyResult) and isinstance(result.output, dict)
                                      and 'error' in result.output) else 'success'
                return result
            except ProtocolError:
                outcome = 'denied'
                raise
            finally:
                self.history.finish(token, outcome)

    def public(self, request) -> WireModel:
        if isinstance(request, HookEventRequest) and not request.params.capability:
            # Correlation-only Claude/MCP data is history, never a Run event or token consumption.
            return PassDecision(decision='pass')
        if isinstance(request, ToolProxyRequest) and request.params.name == 'evolis_list' and self.business:
            context = request.params.context
            if not context.capability and not context.run_id:
                if request.params.arguments == {'instance': 'workflow'}:
                    return ToolProxyResult(output=self.business.workflows())
                if request.params.arguments == {'instance': 'workflow_run'}:
                    return ToolProxyResult(output={'runs': []})
        raise ProtocolError(-32004)

    def authorized(self, request, call: HostParams, run_id: str | None) -> WireModel:
        if not self.business or not self.fence:
            raise ProtocolError(-32004)
        if isinstance(request, (HookEventRequest, ToolProxyRequest)):
            context = request.params if isinstance(request, HookEventRequest) else request.params.context
            if context.run_id and context.run_id != run_id:
                raise ProtocolError(-32004)
        if isinstance(request, HookEventRequest) and request.params.observe_only:
            return PassDecision(decision='pass')
        writing = (call.kind == 'tool' and call.name not in _READ) or (
            call.kind == 'hook' and call.name == 'post_llm_call' and call.turn_id)
        if writing and not self.fence.reserve((call.kind, call.session_id, call.turn_id, call.call_id)):
            raise ProtocolError(-32005)
        output = self.business.forward(call)
        if isinstance(request, HookEventRequest):
            return _decision(output)
        return ToolProxyResult(output=output)
