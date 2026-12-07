"""Claude Code command Hook entry point under the shared Evolis launcher."""

import sys
from argparse import ArgumentTypeError
from importlib import import_module
from pathlib import Path

__all__ = ['add_hook_parser', 'hook_command']


def _absolute_path(text: str) -> Path:
    path = Path(text).expanduser()
    if not path.is_absolute():
        raise ArgumentTypeError('expected an absolute path')
    return path


def add_hook_parser(commands) -> None:
    parser = commands.add_parser('hook', help='Handle an opt-in Claude Code command Hook')
    parser.add_argument('event', choices=('Stop', 'PostToolUse'))
    parser.add_argument('--socket', type=_absolute_path, required=True)
    parser.add_argument('--spool', type=_absolute_path, required=True, help='Private directory for observations')


def hook_command(args, _parser, _source_dir, _argv) -> int:
    hooks = import_module('evolis.adapters.claude_code.hooks')
    return hooks.run_hook(args.event, args.socket, args.spool, streams=(sys.stdin.buffer, sys.stdout, sys.stderr))
