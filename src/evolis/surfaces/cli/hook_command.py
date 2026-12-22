"""Claude Code command Hook entry point under the shared Evolis launcher."""

import sys
from argparse import ArgumentTypeError
from functools import partial
from importlib import import_module
from pathlib import Path

from .daemon_commands import ready_endpoint

__all__ = ['add_hook_parser', 'hook_command']


def _absolute_path(text: str) -> Path:
    path = Path(text).expanduser()
    if not path.is_absolute():
        raise ArgumentTypeError('expected an absolute path')
    return path


def add_hook_parser(commands, profile_options) -> None:
    parser = commands.add_parser('hook', help='Handle an opt-in Claude Code command Hook')
    parser.add_argument('event', choices=('UserPromptSubmit', 'PreToolUse', 'PostToolUse', 'Stop'))
    profile_options(parser)
    parser.set_defaults(profile_parser=parser)
    parser.add_argument('--socket', type=_absolute_path, help='Use an explicit socket without starting a daemon')
    parser.add_argument('--spool', type=_absolute_path, help='Private directory for observations')


def hook_command(args, *, profile_root) -> int:
    parser = args.profile_parser
    if sys.platform not in {'darwin', 'linux'}:
        parser.error('Evolis Hooks require Linux or macOS')
    if args.socket is not None:
        if args.profile is not None or args.profile_root is not None or args.spool is None:
            parser.error('--socket requires --spool and cannot be combined with a Profile')
        endpoint, spool = args.socket, args.spool
    else:
        profile = profile_root(args, parser).resolve()
        lifecycle = import_module('evolis.surfaces.daemon.lifecycle')
        endpoint = partial(ready_endpoint, profile, lifecycle)
        spool = args.spool or profile / 'evolis' / 'claude-spool'
    hooks = import_module('evolis.adapters.claude_code.hooks')
    unix = import_module('evolis.surfaces.daemon.unix_socket')
    return hooks.run_hook(args.event, endpoint, spool, peer_uid=unix.peer_uid,
                          streams=(sys.stdin.buffer, sys.stdout, sys.stderr))
