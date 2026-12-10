"""Read-only issue, reply and runtime monitoring on an authorized Multica route."""

import asyncio
import json
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from re import sub
from shutil import which
from time import monotonic, time
from typing import Any

from evolis.core.await_engine import Observation
from evolis.core.await_engine.provider_io import OutputLimitError, capture
from evolis.core.config.environment import generic_child_env

from .multica_integration import MulticaReadFailure, command_for_bound, is_uuid, response_rows

__all__ = ['KIND', 'MulticaRuntimeObserver']

KIND = 'multica_runtime'
_DONE = frozenset({'done', 'completed'})
_BAD = frozenset({'cancelled', 'canceled', 'failed'})
_HEARTBEAT_LIMIT = 120


def _run(command: list[str], env: Mapping[str, str] | None, budget: float) -> Any:
    executable = which(command[0])
    if not executable:
        raise MulticaReadFailure('executable_missing')
    try:
        code, out, _ = capture([executable, *command[1:]], budget, env=generic_child_env(env))
    except asyncio.TimeoutError:
        raise MulticaReadFailure('timeout') from None
    except OutputLimitError:
        raise MulticaReadFailure('output_limit') from None
    except OSError as exc:
        raise MulticaReadFailure('spawn_error', errno=exc.errno) from None
    if code:
        raise MulticaReadFailure('cli_exit', exit_code=code)
    try:
        return json.loads(out.decode('utf-8-sig'))
    except (ValueError, RecursionError):
        raise MulticaReadFailure('invalid_json') from None


class MulticaRuntimeObserver:
    """Scope is captured from a verified binding, not from the persisted provider target."""

    def __init__(self, command: Sequence[str], env: Mapping[str, str] | None, bound_issue: Mapping[str, str], *,
                 run: Callable[[list[str], Mapping[str, str] | None, float], Any] = _run,
                 clock: Callable[[], float] = time) -> None:
        self.bound_issue = dict(bound_issue)
        self.command = list(command)
        self.env = dict(env) if env is not None else None
        self.run = run
        self.clock = clock


    @classmethod
    def for_profile(cls, root: Path, bound_issue: Mapping[str, str]) -> 'MulticaRuntimeObserver':
        command, env = command_for_bound(root, bound_issue)
        return cls(command, env, bound_issue)

    def observe(self, target: Mapping[str, str], *, budget: float) -> Observation:
        workspace = self.bound_issue['workspace_id']
        issue = self.bound_issue['issue_id']
        runtime = target.get('runtime_id', '')
        if not all(is_uuid(value) for value in (workspace, issue, runtime)):
            raise ValueError('Multica observation requires bound workspace/issue and an exact runtime UUID.')
        if target.get('workspace_id', workspace) != workspace or target.get('issue_id', issue) != issue:
            raise ValueError('Multica target differs from the verified binding.')
        deadline = monotonic() + budget

        def read(*args: str) -> Any:
            return self.run([*self.command, '--workspace-id', workspace, *args, '--output', 'json'], self.env,
                            deadline - monotonic())

        try:
            row = self._read_issue(read, issue, workspace)
            runtimes = response_rows(read('runtime', 'list'), 'runtimes')
            match = next((r for r in runtimes if r.get('id') == runtime and r.get('workspace_id') == workspace), None)
            self._liveness(match)
            return self._completion(read, row, target)
        except MulticaReadFailure as exc:
            facts = {k: str(v) for k, v in exc.facts.items()}
            return Observation('retryable', 'runtime_unreachable',
                               f'Multica runtime {runtime} / issue {issue}: {exc}',
                               suggested_action='Check runtime power, heartbeat, CLI and API connectivity.',
                               facts={**facts, 'runtime_id': runtime, 'issue_id': issue, 'workspace_id': workspace})

    def _read_issue(self, read: Callable[..., Any], issue: str, workspace: str) -> dict[str, Any]:
        row = read('issue', 'get', issue)
        row = row.get('issue', row) if isinstance(row, dict) else None
        if (not isinstance(row, dict) or row.get('id') != issue or row.get('workspace_id') != workspace
                or row.get('project_id') != self.bound_issue.get('project_id')
                or not isinstance(row.get('status'), str)):
            raise MulticaReadFailure('issue_identity_or_status_invalid')
        return row

    def _liveness(self, row: dict[str, Any] | None) -> None:
        if row is None:
            raise MulticaReadFailure('runtime_missing')
        if row.get('status') != 'online':
            raise MulticaReadFailure('runtime_not_online')
        value = row.get('last_heartbeat_at') or row.get('last_seen_at') or row.get('last_heartbeat')
        if value is None:
            # Older CLI versions expose only the API's derived online/offline status.
            return
        try:
            observed = _timestamp(value).astimezone(timezone.utc).timestamp()
        except (ValueError, TypeError, AttributeError, OverflowError):
            raise MulticaReadFailure('invalid_heartbeat') from None
        age = self.clock() - observed
        if age > _HEARTBEAT_LIMIT:
            raise MulticaReadFailure('heartbeat_lost', heartbeat_age_seconds=int(age))

    def _completion(self, read: Callable[..., Any], issue: dict[str, Any], target: Mapping[str, str]) -> Observation:
        condition = target.get('condition', 'runtime_online')
        if condition == 'runtime_online':
            summary = f'Runtime {target["runtime_id"]} online; issue {issue["id"]} reachable ({issue["status"]}).'
            return Observation('passed', 'runtime_online', summary)
        if condition == 'issue_done':
            return _issue_status(issue)
        if condition == 'child_done':
            child = target.get('child_id', '')
            if not is_uuid(child):
                raise ValueError('A child await requires the child UUID.')
            row = self._read_issue(read, child, issue['workspace_id'])
            if row.get('parent_issue_id') != issue['id']:
                return Observation('mid_failed', 'child_not_in_scope', 'Child is not attached to the bound issue.')
            return _issue_status(row)
        if condition == 'reply':
            return _reply(read, issue['id'], target)
        raise ValueError('Unknown Multica await condition.')


def _issue_status(row: dict[str, Any]) -> Observation:
    status = row['status']
    if status in _DONE:
        return Observation('passed', 'issue_done', f'Issue {row["id"]} completed.')
    if status in _BAD:
        return Observation('mid_failed', 'issue_failed', f'Issue {row["id"]} ended without success.',
                           suggested_action='Inspect the bound issue.')
    return Observation('running', evidence_summary=f'Issue {row["id"]} is still active.')


def _reply(read: Callable[..., Any], issue: str, target: Mapping[str, str]) -> Observation:
    root, reply, author = (target.get(key, '') for key in ('thread_id', 'reply_id', 'author_id'))
    after = target.get('after', '')
    if not is_uuid(root) or (reply and (not is_uuid(reply) or reply == root)) or (not reply and not is_uuid(author)):
        raise ValueError('A reply await needs a thread and either a reply UUID or an author UUID and cutoff.')
    cutoff = None if reply else _timestamp(after)
    rows = response_rows(read('issue', 'comment', 'list', issue, '--thread', root, '--full'), 'comments')
    by_id = {r.get('id'): r for r in rows if is_uuid(r.get('id')) and r.get('issue_id') == issue}
    if len(by_id) != len(rows) or root not in by_id or by_id[root].get('parent_id') is not None:
        raise MulticaReadFailure('thread_identity_invalid')
    for cid, row in by_id.items():
        if cid == root or not _in_thread(by_id, cid, root):
            continue
        if cid == reply or _new_reply(row, author, cutoff):
            return Observation('passed', 'reply_received', f'Reply {cid} found in thread {root} on issue {issue}.')
    return Observation('running', evidence_summary=f'Waiting for the specified reply in thread {root}.')


def _timestamp(value: str) -> datetime:
    compatible = sub(r'(\.\d{6})\d+(?=[+-])', r'\1', value.replace('Z', '+00:00'))
    stamp = datetime.fromisoformat(compatible)
    if stamp.tzinfo is None:
        raise ValueError('A timezone is required for Multica timestamps.')
    return stamp


def _new_reply(row: dict[str, Any], author: str, cutoff: datetime | None) -> bool:
    if cutoff is None or row.get('author_id') != author:
        return False
    try:
        return _timestamp(row['created_at']) > cutoff
    except (AttributeError, KeyError, ValueError):
        raise MulticaReadFailure('invalid_reply_timestamp') from None


def _in_thread(rows: dict[str, Any], cid: str, root: str) -> bool:
    visited = set()
    while cid != root:
        if cid in visited or cid not in rows:
            return False
        visited.add(cid)
        cid = rows[cid].get('parent_id')
    return True
