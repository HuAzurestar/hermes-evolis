"""Choose a single business owner before registering any host callbacks."""

import sys
from contextvars import ContextVar
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING or sys.platform == 'darwin':
    if TYPE_CHECKING or __package__ == 'evolis._plugin':
        from evolis.adapters.hermes.shim import HermesShim
        from evolis.adapters.hermes.wake_state import deliver_to_host
        from evolis.gateway.host_channel import HostPeer
        from evolis.gateway.native_host import NativeHost
    else:
        from .adapters.hermes.shim import HermesShim
        from .adapters.hermes.wake_state import deliver_to_host
        from .gateway.host_channel import HostPeer
        from .gateway.native_host import NativeHost

__all__ = ['activate', 'bind_host', 'bind_scope', 'host_root', 'main_process', 'native_request',
           'normalize_questions']

native_request: ContextVar[Any] = ContextVar('evolis_native_request', default=None)


def host_root(ctx) -> Path:
    if hasattr(ctx, 'bind_services'):
        return ctx.profile_root
    return import_module('hermes_constants').get_hermes_home().resolve()


def main_process(root: Path) -> bool:
    if native_request.get() is not None:
        return True
    return (not import_module('agent.delegation_context').is_delegated_child_process_context()
            and host_root(None) == root)


def activate(bind, on_unload, service, services, start):
    external, await_tool = services
    if bind:
        bind(service, external, await_tool)
    else:
        start(on_unload, service.config, external)


def bind_scope(ctx, variable, factory):
    if hasattr(ctx, 'bind_clarify'):
        ctx.bind_clarify(variable, factory)


def normalize_questions(questions):
    call = native_request.get()
    if call is not None:
        questions = call.facts.get('normalized')
        return questions, not questions
    return import_module('tools.clarify_tool')._normalize_questions(questions)


def bind_host(ctx, caller, ids, viewer, restore) -> bool:
    if sys.platform != 'darwin' or not callable(getattr(ctx, 'on_unload', None)):
        return False
    root = host_root(ctx)
    managed = Path(__file__).resolve().parent == root / 'plugins' / 'evolis'
    if not managed and not (root / 'evolis' / 'daemon' / 'rpc.sock').exists():
        return False
    link = NativeHost(root, ctx, (caller, ids, viewer, restore, deliver_to_host), HermesShim, HostPeer)
    link.register(managed=managed)
    return True
