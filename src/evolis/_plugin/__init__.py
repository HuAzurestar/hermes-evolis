"""Hermes Run control and passive observers for the local debug dashboard."""

from functools import partial
from http.client import HTTPConnection
import json
from queue import Full, Queue
from threading import Thread


HOOKS = ("pre_llm_call", "post_llm_call", "pre_tool_call", "post_tool_call")
IDS = ("session_id", "turn_id", "tool_call_id")
UNKNOWN = "unknown"


def _host_text(value):
    # Bound retained text; never stringify arbitrary host objects.
    return value if type(value) is str and 0 < len(value) <= 512 and value.strip() else UNKNOWN


class _Relay:
    def __init__(self, port):
        self.port = port
        self.events = Queue(maxsize=100)
        Thread(target=self._run, name="evolis-hook-relay", daemon=True).start()

    def observe(self, hook, **facts):
        event = {"hook": hook, **{key: _host_text(facts.get(key)) for key in IDS}}
        if hook in ("pre_tool_call", "post_tool_call"):
            event["tool_name"] = _host_text(facts.get("tool_name"))
        if hook == "post_tool_call":
            event["status"] = _host_text(facts.get("status"))
            duration = facts.get("duration_ms")
            if type(duration) is int and 0 <= duration <= 2**63 - 1:
                event["duration_ms"] = duration
        try:
            self.events.put_nowait(event)
        except Full:
            pass  # Best effort: never wait for the dashboard or retry stale events.
        # Returning None is required: the pre hooks can steer or veto calls.

    def _run(self):
        while True:
            event = self.events.get()
            try:
                self._send(event)
            except Exception:
                # Transport is not a tool outcome; do not log private data.
                pass

    def _send(self, event):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=0.5)
        try:
            conn.request("POST", "/events", json.dumps(event, ensure_ascii=True),
                         {"Content-Type": "application/json"})
            conn.getresponse().close()
        finally:
            conn.close()


def _disabled(**facts):
    return None


def _host_caller(session_id, root):
    # 647db4dd: dispatch supplies the acting agent's ID; check it against
    # the task-local ID, not get_session_env's ambient environment fallback.
    from agent.delegation_context import is_delegated_child_process_context
    from gateway.session_context import _bound_session_value, bound_session_key
    from hermes_constants import get_hermes_home
    if (is_delegated_child_process_context() or get_hermes_home().resolve() != root
            or _host_text(session_id) == UNKNOWN
            or _bound_session_value('HERMES_SESSION_ID') != session_id):
        raise PermissionError('A confirmed main Hermes session is required.')
    route = bound_session_key()
    return session_id, route if _host_text(route) != UNKNOWN else ''


def _register_run_tools(ctx):
    from hermes_constants import get_hermes_home
    from tools.registry import registry
    # The launcher and Hermes run in separate interpreters. The installer
    # ships the same core sources beside the deployed plugin entry point.
    if __package__ == 'evolis._plugin':
        from ..session_binding import Caller, SessionBinding
        from ..workflow import CapabilityRegistry
        from ..task_tools import dispatch_task_tool
        from ..workspace import WORKSPACE_TOOLS
    else:
        from .session_binding import Caller, SessionBinding
        from .workflow import CapabilityRegistry
        from .task_tools import dispatch_task_tool
        from .workspace import WORKSPACE_TOOLS

    root = get_hermes_home().resolve()
    service = SessionBinding(root)

    def register_tool(name, description, properties, required, execute):
        def handler(args, *, session_id=None):
            try:
                caller = Caller(*_host_caller(session_id, root))
                if (not isinstance(args, dict) or set(args) - properties.keys() or required - args.keys()
                        or any(not isinstance(value, dict) if properties[key]['type'] == 'object'
                               else type(value) is not str or not value.strip()
                               for key, value in args.items())):
                    raise ValueError('Invalid Evolis tool arguments.')
                return json.dumps(execute(caller, args), ensure_ascii=False)
            except (PermissionError, ValueError) as exc:
                return json.dumps({'error': str(exc)}, ensure_ascii=False)
            except OSError:
                return json.dumps({'error': 'Could not access Run storage; no successful change was confirmed.'})

        ctx.register_tool(name=name, toolset='evolis', schema={
            'name': name, 'description': description,
            'parameters': {'type': 'object', 'properties': properties,
                           'required': sorted(required), 'additionalProperties': False},
        }, handler=handler)

    def run(caller, args):
        tools = {name: entry.handler for name in registry.get_all_tool_names()
                 if (entry := registry.get_entry(name)) is not None}
        return service.run(caller, args, CapabilityRegistry({**tools, **WORKSPACE_TOOLS}, {}))

    register_tool('evolis_list', 'List workflow definitions or the Run controlled by this session.',
                  {'instance': {'type': 'string', 'enum': ['workflow', 'workflow_run']}},
                  {'instance'}, lambda caller, args: service.list(caller, args['instance']))
    register_tool('evolis_run', 'Create and bind a Run, or reconnect your current Run. Supply exactly one argument.',
                  {'workflow_name': {'type': 'string'}, 'run_id': {'type': 'string'}}, set(), run)
    register_tool('evolis_logout', 'Release control of your current Run without deleting its progress.',
                  {}, set(), lambda caller, args: service.logout(caller))
    register_tool('evolis_task_tool', 'Call an allowed tool for your current claimed task in its bound Git worktree.',
                  {'task_name': {'type': 'string'}, 'tool_name': {'type': 'string'},
                   'tool_args': {'type': 'object', 'description': 'Tool parameters; optional cwd must match the Run worktree.'}},
                  {'task_name', 'tool_name', 'tool_args'},
                  lambda caller, args: dispatch_task_tool(service, caller, **args))


def register(ctx):
    port = ctx.get_config("dashboard_port")
    relay = None
    if type(port) is int and 1 <= port <= 65535:
        try:
            relay = _Relay(port)
        except RuntimeError:
            pass  # Thread unavailable: leave the hooks passive.
    for hook in HOOKS:
        ctx.register_hook(hook, partial(relay.observe, hook) if relay else _disabled)
    _register_run_tools(ctx)
