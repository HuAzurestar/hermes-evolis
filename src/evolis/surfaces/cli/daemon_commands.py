"""Opt-in daemon lifecycle and MCP stdio CLI composition."""

import sys
from importlib import import_module
from pathlib import Path

__all__ = ['add_daemon_parsers', 'daemon_command', 'ready_endpoint']


def add_daemon_parsers(commands, profile_options) -> None:
    daemon = commands.add_parser('daemon', help='Control the local Profile daemon')
    actions = daemon.add_subparsers(dest='daemon_action', required=True)
    for action, help_text in {
        'start': 'Start the Profile daemon and wait for readiness',
        'stop': 'Stop the Profile daemon and wait for shutdown',
        'status': 'Show the Profile daemon status',
    }.items():
        leaf = actions.add_parser(action, help=help_text)
        profile_options(leaf)
        leaf.set_defaults(profile_parser=leaf)
    mcp = commands.add_parser('mcp', help='Serve the Profile daemon tools over MCP stdio')
    profile_options(mcp)
    mcp.set_defaults(profile_parser=mcp)


def ready_endpoint(profile: Path, lifecycle) -> Path:
    """Serialize cold starts through the lifecycle owner, never by retrying an RPC."""
    try:
        if sys.platform == 'darwin':
            lifecycle.start_daemon(profile)
        return lifecycle.socket_path(profile)
    except (lifecycle.DaemonError, OSError):
        rpc = import_module('evolis.contracts.rpc')
        raise rpc.ProtocolError(-32003) from None


class _ProfileTools:
    """Prepare only validated operations, including after a long-lived MCP session goes idle."""

    def __init__(self, profile: Path, lifecycle, client):
        self.profile = profile
        self.lifecycle = lifecycle
        self.client = client

    def _ready(self):
        return self.client.LocalRPCClient(ready_endpoint(self.profile, self.lifecycle))

    def list_tools(self, context):
        return self._ready().list_tools(context)

    def call_tool(self, params):
        return self._ready().call_tool(params)


def daemon_command(args, *, profile_root, on_missing) -> int:
    if sys.platform not in {'linux', 'darwin'}:
        sys.stderr.write('Evolis daemon and MCP require Linux or macOS.\n')
        return 1
    try:
        lifecycle = import_module('evolis.surfaces.daemon.lifecycle')
        if args.command == 'mcp':
            client = import_module('evolis.surfaces.daemon.client')
            proxy = import_module('evolis.adapters.mcp_generic.stdio')
    except ModuleNotFoundError as exc:
        return on_missing(exc)

    try:
        profile = profile_root(args, args.profile_parser).resolve()
        if args.command == 'mcp':
            rpc = _ProfileTools(profile, lifecycle, client)
            proxy.serve_stdio(rpc, sys.stdin.buffer, sys.stdout.buffer)
            return 0
        actions = {'start': lifecycle.start_daemon, 'stop': lifecycle.stop_daemon, 'status': lifecycle.daemon_status}
        status = actions[args.daemon_action](profile)
        sys.stdout.write(f'{status}\n')
        return int(status == 'unavailable')
    except lifecycle.DaemonError as exc:
        sys.stderr.write(f'evolis {args.command}: {exc}\n')
    except OSError:
        sys.stderr.write(f'evolis {args.command}: local I/O failed\n')
    except KeyboardInterrupt:
        return 130
    return 1
