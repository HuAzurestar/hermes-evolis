"""Profile-owned composition of the shared Hermes registrations and wake services."""

import json
from collections import defaultdict
from contextlib import ExitStack
from pathlib import Path
from threading import Event, Thread
from typing import Any

from evolis._plugin import GUIDE_PREFIX, register
from evolis._plugin.routing import native_request
from evolis.adapters.hermes.trajectory_hermes import HOOKS, HermesTrajectory
from evolis.adapters.hermes.wake_state import deliver_to_host
from evolis.contracts.rpc import HostParams, ProtocolError, ToolSpec
from evolis.core.session_binding import Caller
from evolis.core.trajectory.trajectory_business import claim_tags
from evolis.gateway.daemon_receipts import IngressFence
from evolis.gateway.host_channel import HostChannel

__all__ = ['Business']

_MAX_SCOPES = 128


class _Lifecycle:
    def __init__(self, channel: HostChannel):
        self.channel = channel

    def invoke(self, method: str, **params):
        call = native_request.get()
        return self.channel.call(call.route, method, dict(params, session_id=call.session_id))

    def launch(self, request):
        return self.invoke('launch', request=request)

    def wait(self, handle, *, timeout_seconds):
        return self.invoke('wait', handle=handle, timeout_seconds=timeout_seconds)

    def result(self, handle):
        return self.invoke('result', handle=handle)


class Business:
    """The daemon is the only host assembly with an active resident lease."""

    plugin_id = 'evolis'
    has_gateway_message_injector = True
    has_tui_message_injector = True

    def __init__(self, root: Path):
        self.profile_root = root
        self.channel = HostChannel(root)
        self.fence = IngressFence(root)
        self.subagent_lifecycle = _Lifecycle(self.channel)
        self._manager = self
        self.tools: dict = {}
        self.schemas: dict = {}
        self.hooks: dict = defaultdict(list)
        self.middleware: dict = {}
        self.scopes: dict = {}
        self.trajectory = None
        self.owner = False
        self.stack = ExitStack()
        self.stop = Event()
        register(self)
        for name in HOOKS:
            self.hooks.setdefault(name, [])

    def get_config(self, _key):
        return None

    def bind_services(self, binding, external, await_tool):
        self.binding, self.external = binding, external
        self.local_resume, self.external.resume = external.resume, self.resume
        self.await_tool = await_tool
        external.recover_child = self.recover_child

    def recover_child(self, snapshot):
        def read(binding, handle):
            return self.channel.call(binding['session_key'], 'result',
                                     {'session_id': binding['session_id'], 'handle': handle})

        self.await_tool.recover_child(snapshot, read)

    def bind_clarify(self, variable, factory):
        self.variable, self.factory = variable, factory

    def register_system_prompt_section(self, _key, content):
        self.guide = content

    def register_tool(self, *, name, schema, handler, toolset):
        if name in self.tools or toolset != 'evolis' or not name.startswith('evolis_'):
            raise ValueError('Invalid Evolis tool registration')
        self.tools[name], self.schemas[name] = handler, schema

    def register_hook(self, name, handler):
        self.hooks[name].append(handler)

    def register_middleware(self, name, handler):
        self.middleware[name] = handler

    def specs(self) -> list[ToolSpec]:
        return [ToolSpec(name=name, description=row['description'], input_schema=row['parameters'])
                for name, row in self.schemas.items()]

    def _gateway_injection_allowed(self) -> bool:
        return self.owner and (self.channel.available() or self.binding.config.pin().settings.allow_local_cli_wake)

    def inject_message(self, message, *, session_key):
        if not self.owner or not self.channel.available():
            return False
        key = ('wake', message)
        if not self.fence.reserve(key):
            raise RuntimeError('Delivery already attempted; reconcile the original receipt.')
        result = self.channel.call(session_key, 'inject', {'route': session_key, 'message': message})
        if result is False:
            self.fence.refused(key)
        return result is True

    def resume(self, root, session_id, message):
        key = ('wake', message)
        if not self.owner or not self.fence.reserve(key):
            return {'status': 'uncertain', 'reason': 'gateway_admission_unconfirmed'}
        receipt = self.local_resume(root, session_id, message)
        if receipt.get('status') not in ('scheduled', 'uncertain'):
            self.fence.refused(key)
        return receipt

    def inject_tui_message(self, *, session_key, content, plugin_id):
        return plugin_id == self.plugin_id and deliver_to_host(self, content, session_key)

    def start(self) -> bool:
        # A pre-cutover installed plugin can write without participating in
        # the new host protocol. Never run a second business owner alongside it.
        installed = self.profile_root / 'plugins' / 'evolis'
        if installed.exists() and not (installed / 'gateway' / 'host_channel.py').is_file():
            return False
        lease = self.external.lease.tick(resident=True)
        if not self.stack.enter_context(lease):
            return False
        self.channel.start()
        self.stack.callback(self.channel.close)
        self.binding.config.start()
        self.stack.callback(self.binding.config.close)
        self.owner = True
        thread = Thread(target=self.supervise, name='evolis-daemon-wake', daemon=True)
        thread.start()
        self.stack.callback(thread.join)
        return True

    def supervise(self) -> None:
        while not self.stop.wait(2):
            try:
                self.external.lease.refresh()
                self.external.sweep()
            except (OSError, ValueError, RuntimeError):
                continue  # Reconcile the original durable state on the next tick.

    def close(self) -> None:
        self.owner = False
        self.external.close()
        self.stop.set()
        self.stack.close()

    def workflows(self):
        return self.binding.list(Caller('', ''), 'workflow')

    def current_run(self, sid: str) -> str | None:
        rows = self.binding.list(Caller(sid, ''), 'workflow_run')['runs']
        return rows[0]['run_id'] if len(rows) == 1 else None

    def tags(self, session_id):
        return claim_tags(self.binding.bound_run(Caller(session_id, native_request.get().route)))

    def observe(self, hook: str, facts: dict) -> None:
        if self.trajectory is None:
            self.trajectory = HermesTrajectory(self.profile_root, binding_tags=self.tags, system_guide=self.guide)
            self.stack.callback(self.trajectory.close)
        self.trajectory.observe(hook, **facts)

    def forward(self, call: HostParams) -> Any:
        if not self.owner or not self.channel.authorized(call.capability):
            raise ProtocolError(-32004)
        token = native_request.set(call)
        try:
            return self.handle(call)
        finally:
            native_request.reset(token)

    def handle(self, call: HostParams) -> Any:
        if call.kind == 'catalog':
            return {'hooks': list(self.hooks), 'tools': list(self.schemas.values()), 'guide': self.guide}
        if call.kind == 'tool':
            if call.name not in self.tools or not call.turn_id or not call.call_id:
                raise ProtocolError(-32004)
            return json.loads(self.tools[call.name](call.facts, session_id=call.session_id))
        if call.kind == 'guide':
            result = self.middleware['llm_request'](session_id=call.session_id, turn_id=call.turn_id,
                                                    request={'input': []}, api_mode='codex_responses')
            if result:
                result['context'] = result.pop('request')['instructions'].split(GUIDE_PREFIX, 1)[1]
            return result
        key = (call.session_id, call.turn_id, call.call_id)
        if call.kind == 'clarify':
            return self.clarify(key, call)
        if call.name not in self.hooks:
            raise ProtocolError(-32602)
        facts = dict(call.facts, session_id=call.session_id, turn_id=call.turn_id, tool_call_id=call.call_id)
        if call.submission:
            facts['conversation_history'] = [{'content': facts.get('user_message')}]
        scope_token = self.variable.set(self.scopes.get(key))
        try:
            results = [callback(**facts) for callback in self.hooks[call.name]]
            if call.name in HOOKS and facts.get('trajectory_enabled') is True:
                self.observe(call.name, facts)
            return next((r for r in results if r is not None), None)
        finally:
            self.variable.reset(scope_token)

    def clarify(self, key: tuple, call: HostParams):
        if call.name == 'open' and key not in self.scopes and all(key) and len(self.scopes) < _MAX_SCOPES:
            self.scopes[key] = self.factory(key)
            return None
        if call.name != 'close' or key not in self.scopes:
            raise ProtocolError(-32602)
        scope = self.scopes.pop(key)
        result = call.facts.get('result')
        try:
            if scope.ask and not scope.ask.wait and isinstance(result, str) and json.loads(result) == {
                    'error': scope.ask.marker + ' deferred to Dashboard.'}:
                scope.receipt = scope.ask.begin_native()
            if scope.ask and (scope.receipt is not None or scope.ask.wait):
                return json.dumps(scope.receipt or scope.ask.finish(None), ensure_ascii=False)
            return result
        finally:
            if scope.ask:
                scope.ask.bridge.close()
