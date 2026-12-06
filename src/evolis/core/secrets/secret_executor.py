"""Reviewed credential consumers only. No shell, inherited env, or output capture."""
import os
from pathlib import Path
import subprocess
import sys
from typing import cast

from .env_secrets import SecretError, environment, select_secret


# Fixed read-only endpoint. Never follow redirects or read a response body.
# Isolate the interpreter from the worktree, site hooks, proxies and user config.
GITHUB_CHECK = 'evolis_verify_github_credential'
_GITHUB_CHECK = """\
import http.client, os, sys
connection = http.client.HTTPSConnection('api.github.com', timeout=8)
connection.request('GET', '/user', headers={'Authorization': 'Bearer ' + os.environ.pop('GH_TOKEN'),
                                           'User-Agent': 'evolis-credential-check'})
sys.exit(0 if connection.getresponse().status == 200 else 1)
"""
_CONSUMERS = {GITHUB_CHECK: ('GH_TOKEN', (sys.executable, '-I', '-S', '-c', _GITHUB_CHECK))}


def execute(profile, run_id, tool_name, args):
    if args or tool_name not in _CONSUMERS:
        raise SecretError('Unauthorized credential consumer.')
    name, argv = _CONSUMERS[tool_name]
    env = {name: select_secret(cast(str | Path, profile), cast(str, run_id), name)}
    if os.name == 'nt':
        env['SystemRoot'] = environment.require_environment_value('SystemRoot')
    try:
        status = subprocess.run(argv, env=env, cwd=Path(sys.executable).resolve().parent,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=12, close_fds=True, check=False).returncode
    except (OSError, ValueError, subprocess.SubprocessError):
        status = -1
    finally:
        env.clear()
    if status:
        raise SecretError('Credential verification failed.')
    return {'verified': True}
