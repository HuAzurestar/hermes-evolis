"""Compare base and assembled Git objects for the Pack CI declaration, never working copies."""

import os
import re
import shutil
from pathlib import Path

from ...core.config import git_child_env  # noqa: TID252 - relocatable Hermes payload
from .workspace import WorkspaceError, run_local_git_bytes

__all__ = ['pinned_blob']

_LIMIT = 65536
_PATH = re.compile(r'(?:\.evolis/train-ci\.json|\.github/workflows/[A-Za-z0-9_-]+\.ya?ml)')


def pinned_blob(repo: Path, base: str, head: str, name: str) -> bytes:
    """Read a bounded regular file only when both exact commits agree on the whole entry."""
    if not _PATH.fullmatch(name) or not all(re.fullmatch('[0-9a-f]{40}', ref) for ref in (base, head)):
        raise WorkspaceError('invalid_pack_policy_input')
    env = dict(git_child_env(), GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
               GIT_NO_REPLACE_OBJECTS='1', GIT_OPTIONAL_LOCKS='0')
    search = os.pathsep.join(item for item in os.get_exec_path(env) if Path(item).is_absolute())
    executable = shutil.which('git', path=search)
    if not executable:
        raise WorkspaceError('pack_policy_git_unavailable')

    def read(git: str, *args: str) -> bytes:
        result = run_local_git_bytes(repo, git, '--no-pager', *args, env=env)
        if result.returncode:
            raise WorkspaceError('unreadable_pack_policy')
        return result.stdout

    entry = read(executable, 'ls-tree', '-z', base, '--', name)
    if not entry:
        raise WorkspaceError('pack_ci_policy_missing')
    if entry != read(executable, 'ls-tree', '-z', head, '--', name):
        raise WorkspaceError('pack_ci_policy_changed')
    meta, _, path = entry.partition(b'\t')
    match = re.fullmatch(rb'100644 blob ([0-9a-f]{40})', meta)
    if not match or path != name.encode('ascii') + b'\0':
        raise WorkspaceError('invalid_pack_policy_file')
    oid = match[1].decode('ascii')
    if not 0 < int(read(executable, 'cat-file', '-s', oid)) <= _LIMIT:
        raise WorkspaceError('invalid_pack_policy_size')
    return read(executable, 'cat-file', 'blob', oid)
