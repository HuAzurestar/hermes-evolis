"""Multica CLI endpoint. Never synthesize a business verdict or retry a write."""

import json
import re
import sqlite3
import subprocess
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .multica_ledger import Operation, digest

__all__ = ['BoundWorkspace', 'Command', 'Delivery', 'Endpoint', 'Failure', 'exchange', 'read_json']

_UUID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')
_RUN = re.compile('[0-9a-f]{32}')


class Endpoint(str):
    """Carry the trusted Profile through existing argv prefix expansion, never via child env."""

    root: Path
    generation: str

    def __new__(cls, executable: str, root: Path, generation: str = ''):
        obj = super().__new__(cls, executable)
        obj.root = Path(root).resolve()
        obj.generation = generation
        return obj

    def __getnewargs__(self):
        return str(self), self.root, self.generation


class BoundWorkspace(str):
    """The prefix shared by both legacy and configured routes retains the Run even without cwd."""

    owner: str
    parent: str | None
    slot: str | None

    def __new__(cls, workspace: str, owner: str, parent: str | None, slot: str | None):
        obj = super().__new__(cls, workspace)
        obj.owner, obj.parent, obj.slot = owner, parent, slot
        return obj

    def __getnewargs__(self):
        return str(self), self.owner, self.parent, self.slot


class Failure(ValueError):
    def __init__(self, kind: str, **facts: int | None):
        self.kind = kind
        self.facts = facts
        super().__init__(kind)


def _id(value: object) -> bool:
    return isinstance(value, str) and bool(_UUID.fullmatch(value))


def _option(argv: list[str], flag: str) -> str:
    return (argv[argv.index(flag) + 1:] or [''])[0] if flag in argv else ''


def _purpose(args: list[str]) -> str:
    if args[:2] == ['comment', 'add']:
        return 'comment_add'
    if args[:2] == ['comment', 'list']:
        return 'comments'
    if args[:1] == ['create']:
        return 'create'
    if args[:1] in (['update'], ['status']):
        return 'update'
    if args[:1] in (['runs'], ['run-messages'], ['timeline']):
        return 'runs'
    return 'status'


@dataclass(frozen=True)
class _Request:
    purpose: str
    scope: str
    workspace: str
    args: list[str]

    @classmethod
    def parse(cls, argv: Sequence[str], generation: str) -> '_Request':
        cmd = list(argv)
        workspace = _option(cmd, '--workspace-id')
        index = cmd.index('--workspace-id') + 2 if workspace else len(cmd)
        args = cmd[index + 1:] if cmd[index:index + 1] == ['issue'] else []
        return cls(_purpose(args), digest(generation, cmd[:index]), workspace, args)

    def owner(self, cwd: Path | None) -> str:
        if isinstance(self.workspace, BoundWorkspace) and _RUN.fullmatch(self.workspace.owner):
            return self.workspace.owner
        if not cwd:
            return ''
        path = Path(cwd)
        # Flat worktrees end in a Run ID; nested worktrees add one repository component.
        return next((name for name in (path.name, path.parent.name) if _RUN.fullmatch(name)), '')

    def _update(self, owner: str, status: str, agent: str, detach: bool = False) -> str:
        key = digest(self.scope, owner, 'update', self.args[1], status, agent)
        if detach:
            return digest(key, 'detach')
        route = self.workspace
        if isinstance(route, BoundWorkspace) and route.slot and route.parent == self.args[1]:
            return digest(key, route.slot)
        return key

    def write_key(self, data: str | None, owner: str) -> str | None:
        if self.purpose == 'comment_add':
            return digest(self.scope, 'comment', self.args[2], data)
        if self.purpose == 'create':
            return digest(self.scope, 'create', _option(self.args, '--parent'), _option(self.args, '--title'),
                          _option(self.args, '--assignee-id'), _option(self.args, '--project'), data)
        if self.purpose == 'update':
            status = self.args[2] if self.args[0] == 'status' else _option(self.args, '--status')
            return self._update(owner, status, _option(self.args, '--assignee-id'), '--parent=' in self.args)
        if data is not None:
            return digest(self.scope, self.args, data)
        return None

    def matches(self, value: Any, owner: str) -> dict[str, str]:
        if self.purpose == 'comments' and '--full' in self.args and isinstance(value, list):
            return self._comments(value)
        if self.args[:1] == ['get'] and isinstance(value, dict):
            return self._issue(value.get('issue', value), owner)
        return {}

    def _comments(self, rows: list) -> dict[str, str]:
        issue = self.args[2]
        thread = _option(self.args, '--thread')
        pairs = []
        seen = set()
        for row in rows:
            if not isinstance(row, dict) or not _id(row.get('id')) or row['id'] in seen:
                return {}
            seen.add(row['id'])
            if (row.get('issue_id') != issue or row.get('workspace_id', self.workspace) != self.workspace
                    or row.get('parent_id', False) is not None or row.get('content_truncated')
                    or not isinstance(row.get('content'), str) or (thread and row['id'] != thread)):
                continue
            pairs.append((digest(self.scope, 'comment', issue, row['content']), row['id']))
        return _unique(pairs)

    def _issue(self, row: Any, owner: str) -> dict[str, str]:
        if (not isinstance(row, dict) or not _id(row.get('id')) or row['id'] != self.args[1]
                or row.get('workspace_id') != self.workspace):
            return {}
        receipt = digest(row['id'])
        matches = {}
        if row.get('assignee_type') == 'agent' and _id(row.get('parent_issue_id')):
            key = digest(self.scope, 'create', row['parent_issue_id'], row.get('title'),
                         row.get('assignee_id'), row.get('project_id') or '', row.get('description'))
            matches[key] = receipt
        if row.get('status') and owner:
            for agent in ('', row.get('assignee_id') or ''):
                matches[self._update(owner, row['status'], agent)] = receipt
                if row.get('parent_issue_id', False) is None and row.get('stage', False) is None:
                    matches[self._update(owner, row['status'], agent, detach=True)] = receipt
        return matches


def _unique(pairs: list[tuple[str, str]]) -> dict[str, str]:
    counts = Counter(key for key, _ in pairs)
    return {key: digest(ref) for key, ref in pairs if counts[key] == 1}


def _receipt(value: Any, purpose: str) -> str | None:
    if isinstance(value, dict) and purpose == 'create':
        value = value.get('issue', value)
    if isinstance(value, dict) and _id(value.get('id')):
        return digest(value['id'])
    return None


def _perform(op: Operation, request: _Request, invoke: Callable[[], Any]) -> Any:
    try:
        result = invoke()
    except Failure as error:
        op.complete(error.kind)
        raise
    except subprocess.TimeoutExpired:
        op.complete('timeout')
        raise
    except subprocess.SubprocessError:
        op.complete('cli_exit')
        raise
    except OSError:
        op.complete('spawn_error')
        raise
    except (ValueError, RecursionError):
        op.complete('invalid_json')
        raise
    if op.write:
        receipt = _receipt(result, op.purpose)
        op.complete(None if receipt else 'missing_receipt', receipt)
    else:
        op.reconcile(request.matches(result, op.owner or ''))
        op.complete()
    return result


def exchange(argv: Sequence[str], invoke: Callable[[], Any], *, data: str | None = None,
             cwd: Path | None = None) -> Any:
    endpoint = argv[0]
    if not isinstance(endpoint, Endpoint):
        # Standalone discovery reads have no Profile outbox; never infer one from cwd.
        if data is not None or _Request.parse(argv, '').purpose in ('comment_add', 'create', 'update'):
            raise Failure('profile_required')
        return invoke()
    request = _Request.parse(argv, endpoint.generation)
    owner = request.owner(cwd)
    try:
        op = Operation.begin(endpoint.root, request.purpose, owner or None, request.write_key(data, owner))
        return _perform(op, request, invoke)
    except sqlite3.Error:
        raise Failure('ledger_unavailable') from None


def _json(argv, runner: Callable, **options):
    executable = argv[0]
    if executable != 'multica' and (not Path(executable).is_absolute()
                                    or Path(executable.rstrip(' .')).suffix.lower() in ('.cmd', '.bat')):
        raise Failure('executable_invalid')
    # Only the validated executable and individual arguments reach the child.
    # Keep the Endpoint object (and its Profile metadata) inside this process.
    result = runner([str(part) for part in argv], capture_output=True, check=True, **options)
    return result.stdout.decode('utf-8-sig')


class Command(list[str]):
    def __init__(self, argv, env):
        super().__init__(argv)
        self.env = env


class Delivery(list[str]):
    """Explicit Multica dispatch at the existing shared CLI port; no driver fallback."""

    def execute(self, cwd, env, data):
        def invoke():
            payload = None if data is None else data.encode('utf-8')
            return json.loads(_json(self, subprocess.run, cwd=cwd, env=env, input=payload, timeout=30))

        return exchange(self, invoke, data=data, cwd=cwd)


def read_json(argv: list[str], env: Mapping[str, str], *, pairs: Callable, transient: Callable,
              backoff: Sequence[float]) -> Any:
    def invoke():
        try:
            raw = _json(argv, subprocess.run, timeout=20, env=env)
        except subprocess.CalledProcessError as exc:
            kind = 'transient_network_error' if transient(exc) else 'cli_exit'
            raise Failure(kind, exit_code=exc.returncode) from None
        except subprocess.TimeoutExpired:
            raise Failure('timeout') from None
        except OSError as exc:
            kind = 'transient_network_error' if transient(exc) else 'spawn_error'
            raise Failure(kind, errno=exc.errno, winerror=getattr(exc, 'winerror', None)) from None
        except UnicodeDecodeError:
            raise Failure('output_encoding') from None
        except (ValueError, subprocess.SubprocessError):
            raise Failure('subprocess_error') from None
        try:
            return json.loads(raw, object_pairs_hook=pairs)
        except (ValueError, RecursionError):
            raise Failure('invalid_json') from None

    return _retry(argv, invoke, backoff)


def _retry(argv: list[str], invoke: Callable, backoff: Sequence[float]) -> Any:
    for delay in (*backoff, None):
        try:
            return exchange(argv, invoke)
        except Failure as exc:
            if delay is None or exc.kind not in ('timeout', 'transient_network_error'):
                raise
        time.sleep(delay)
    raise AssertionError('Multica retry loop did not complete.')
