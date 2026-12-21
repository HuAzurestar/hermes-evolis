"""Thin native Hermes port. No business writes, local fallback, or tool retries."""

import asyncio
import json
import shutil
from contextvars import ContextVar, copy_context
from functools import partial
from importlib import import_module
from pathlib import Path
from threading import Lock, Thread

__all__ = ['NativeHost']

_MAX_ROUTES = 256
_MAX_FIELD = 256 * 1024
_COMMON = frozenset({'old_session_id', 'tool_name', 'status', 'duration_ms', 'error_type', 'reason', 'retryable',
                     'retry_count', 'max_retries', 'interrupted', 'choice', 'pattern_key', 'kind', 'request_id',
                     'outcome'})
_OBSERVED = ('parent_session_id', 'parent_turn_id', 'child_session_id', 'child_subagent_id', 'child_role',
             'child_status', 'is_first_turn', 'api_mode', 'api_call_count', 'message_count', 'finish_reason',
             'api_request_id', 'platform', 'completed', 'failed', 'old_session_id', 'new_session_id')
_UNAVAILABLE = 'Evolis daemon unavailable or result uncertain. Check the committed receipt before retrying.'


async def _launch(root: Path) -> None:
    executable = shutil.which('evolis')
    if not executable or not Path(executable).is_absolute():
        raise RuntimeError(_UNAVAILABLE)
    child = await asyncio.create_subprocess_exec(
        executable, 'daemon', 'start', '--profile-root', str(root), executable=executable,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    try:
        if await asyncio.wait_for(child.wait(), timeout=15):
            raise RuntimeError(_UNAVAILABLE)
    except asyncio.TimeoutError:
        child.kill()
        await child.wait()
        raise RuntimeError(_UNAVAILABLE) from None


def _bootstrap(root: Path) -> None:
    # Registration may already be running inside a host event loop.
    errors = []

    def run() -> None:
        try:
            asyncio.run(_launch(root))
        except (OSError, RuntimeError):
            errors.append(True)

    thread = Thread(target=run)
    thread.start()
    thread.join()
    if errors:
        raise RuntimeError(_UNAVAILABLE)


def _facts(name: str, data: dict) -> dict:
    fields: dict = {k: v for k, v in data.items() if k in _COMMON and isinstance(v, (str, int, bool))}
    if name in ('pre_llm_call', 'post_llm_call') and isinstance(data.get('user_message'), str):
        fields['user_message'] = data['user_message']
    if name in ('pre_tool_call', 'post_tool_call'):
        if data.get('tool_name') == 'clarify':
            args = data.get('args') or {}
            rows, error = import_module('tools.clarify_tool')._normalize_questions(args.get('questions'))
            if not error:
                fields['normalized'] = rows
        if name == 'post_tool_call':
            for key in ('args', 'result', 'error_message'):
                value = data.get(key)
                if isinstance(value, (str, dict)) and len(json.dumps(value)) <= _MAX_FIELD:
                    fields[key] = value
    return fields


class NativeHost:
    def __init__(self, root, ctx, ports, shim_factory, peer_factory):
        self.root, self.ctx, self.shim_factory = root, ctx, shim_factory
        self.caller, self.ids, self.viewer, self.restore = ports
        self.peer = peer_factory(root, self.callback, self.allowed)
        self.parents: dict = {}
        self.lock = Lock()
        self.scope: ContextVar[dict | None] = ContextVar('native_clarify', default=None)

    def allowed(self) -> bool:
        manager = getattr(self.ctx, '_manager', None)
        return (bool(getattr(manager, 'has_gateway_message_injector', False)
                     or getattr(manager, 'has_tui_message_injector', False))
                and getattr(self.ctx, '_gateway_injection_allowed', lambda: False)() is True)

    def callback(self, method: str, params: dict) -> object:
        if method == 'inject':
            return self.allowed() and self.ctx.inject_message(params['message'], session_key=params['route']) is True
        sid = params['session_id']
        with self.lock:
            context = self.parents[sid].copy()
        return context.run(self.lifecycle, method, params)

    def lifecycle(self, method: str, params: dict) -> object:
        api = self.ctx.subagent_lifecycle
        if method == 'launch':
            result = api.launch(params['request'])
        elif method == 'wait':
            result = api.wait(params['handle'], timeout_seconds=params['timeout_seconds'])
        elif method == 'result':
            result = api.result(params['handle'])
        else:
            raise ValueError('Unsupported host callback')
        return result if isinstance(result, dict) else result.to_dict()

    def register(self, *, managed: bool) -> None:
        directory = self.root / 'evolis' / 'daemon'
        endpoint = directory / 'rpc.sock'
        if managed and not endpoint.exists():
            _bootstrap(self.root)
        self.shim = self.shim_factory(endpoint, directory, timeout=180)
        catalog = self.shim.forward(dict(kind='catalog', name='catalog', session_id='host', route='host',
                                         capability=self.peer.token()))
        self.ctx.on_unload(self.peer.close)
        self.peer.start()
        self.ctx.register_system_prompt_section('evolis.system-guide', catalog['guide'])
        for spec in catalog['tools']:
            self.ctx.register_tool(name=spec['name'], toolset='evolis', schema=spec,
                                   handler=partial(self.tool, spec['name']))
        for hook in catalog['hooks']:
            self.ctx.register_hook(hook, partial(self.hook, hook))
        self.ctx.register_middleware('llm_request', self.guide)
        self.ctx.register_middleware('tool_execution', self.clarify)

    def identity(self, session_id: str | None, *, finalize: bool = False) -> dict:
        if not session_id:
            raise PermissionError
        if finalize:
            if (import_module('agent.delegation_context').is_delegated_child_process_context()
                    or import_module('hermes_constants').get_hermes_home().resolve() != self.root):
                raise PermissionError
            return dict(session_id=session_id, route='finalize')
        sid, route = self.caller(session_id, self.root)
        if not route:
            raise PermissionError
        self.peer.route(route)
        return dict(session_id=sid, route=route)

    def send(self, kind: str, name: str, identity: dict, facts: dict):
        return self.shim.forward(dict(kind=kind, name=name, capability=self.peer.token(), facts=facts, **identity))

    def tool(self, name, args, *, session_id=None):
        try:
            identity = self.identity(session_id)
            ids = self.ids()
            if not ids.get('call_id') or not ids.get('turn_id'):
                raise PermissionError
            with self.lock:
                if len(self.parents) >= _MAX_ROUTES:
                    self.parents.pop(next(iter(self.parents)))
                self.parents[session_id] = copy_context()
            output = self.send('tool', name, {**identity, **ids}, args)
            return json.dumps(output, ensure_ascii=False)
        except (OSError, ValueError, RuntimeError, TypeError):
            return json.dumps({'error': _UNAVAILABLE})

    def fields(self, name: str, data: dict) -> dict:
        fields = _facts(name, data)
        if self.ctx.get_config('trajectory_enabled') is True:
            fields.update(trajectory_enabled=True)
            for key in _OBSERVED:
                if isinstance(data.get(key), (str, bool, int, float)):
                    fields[key] = data[key]
        return fields

    def hook(self, name: str, **data):
        subagent = name in ('subagent_start', 'subagent_stop')
        if data.get('parent_session_id') and not subagent:
            return None
        try:
            sid = data.get('parent_session_id' if subagent else 'session_id')
            if not sid:
                return None
            identity = self.identity(sid, finalize=name == 'on_session_finalize')
            identity.update(turn_id=data.get('turn_id'), call_id=data.get('tool_call_id'))
            if name == 'pre_llm_call':
                history = data.get('conversation_history')
                submission = self.viewer(history)
                if submission and history and history[-1].get('content') == data.get('user_message'):
                    identity['submission'] = submission
            if name.startswith('on_human_input') and (scope := self.scope.get()) and scope['session_id'] == sid:
                identity.update(scope)
            return self.send('hook', name, identity, self.fields(name, data))
        except PermissionError:
            return None
        except (OSError, RuntimeError, ValueError, TypeError):
            if name == 'pre_llm_call' or (name == 'pre_tool_call' and data.get('tool_name') == 'clarify'):
                return {'action': 'block', 'message': _UNAVAILABLE}
            return None

    def guide(self, *, request, api_mode, session_id=None, turn_id=None, **_facts):
        try:
            identity = dict(self.identity(session_id), turn_id=turn_id)
            # Never transmit request history. Validate the host shape before consuming a reply.
            self.restore(request, api_mode, '')
            result = self.send('guide', 'llm_request', identity, {})
            if result:
                result['request'] = self.restore(request, api_mode, result.pop('context'))
            return result
        except (OSError, RuntimeError, ValueError, TypeError):
            return None

    def clarify(self, *, tool_name, next_call, session_id=None, turn_id=None, tool_call_id=None):
        if tool_name != 'clarify':
            return next_call()
        try:
            identity = dict(self.identity(session_id), turn_id=turn_id, call_id=tool_call_id)
        except PermissionError:
            return next_call()
        token = self.scope.set(identity)
        try:
            self.send('clarify', 'open', identity, {})
            result = next_call()
            return self.send('clarify', 'close', identity, {'result': result})
        finally:
            self.scope.reset(token)
