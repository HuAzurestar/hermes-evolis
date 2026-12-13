"""Read-only GitHub CI observer for an exact PR head."""

import asyncio
import json
import re
from collections.abc import Callable, Mapping
from shutil import which
from time import monotonic
from typing import Any

from ...core.await_engine import Observation  # noqa: TID252 - relocatable Hermes payload
from ...core.await_engine.provider_io import OutputLimitError, capture  # noqa: TID252 - relocatable Hermes payload
from ...core.trajectory.trajectory import redact  # noqa: TID252 - relocatable Hermes payload

__all__ = ['KIND', 'GitHubCIObserver', 'GitHubReadError', 'read_gh_bytes', 'decode_gh_json', 'validate_pr_target']

KIND = 'github_ci'
_POSITIVE = re.compile(r'[1-9][0-9]{0,18}')
_SHA = re.compile(r'[0-9a-f]{40}')
_REPO = re.compile(r'[a-zA-Z0-9_-]+/[a-zA-Z0-9_.-]+')
_ACTION_JOB = re.compile(r'https://github\.com/([^/]+/[^/]+)/actions/runs/(\d+)/job/(\d+)')
_ANSI = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')
_LOG_BYTES = 8192
_LOG_LINES = 12
_LOG_CHARS = 1200
_GREEN = frozenset({'success', 'neutral', 'skipped'})
_NEGATIVE = frozenset({'failure', 'cancelled', 'timed_out', 'action_required', 'startup_failure', 'stale'})


class GitHubReadError(Exception):
    def __init__(self, kind: str, **facts: str) -> None:
        super().__init__(kind)
        self.kind = kind
        self.facts = facts


def _gh(arguments: list[str], budget: float) -> bytes:
    executable = which('gh')
    if not executable:
        raise GitHubReadError('executable_missing')
    try:
        code, out, err = capture([executable, *arguments], budget,
                                 stdout_tail=_LOG_BYTES if arguments[-1].endswith('/logs') else None)
    except asyncio.TimeoutError:
        raise GitHubReadError('timeout') from None
    except OutputLimitError:
        raise GitHubReadError('output_limit') from None
    except OSError as exc:
        raise GitHubReadError('spawn_error', errno=str(exc.errno)) from None
    if code:
        text = err.lower()
        kind = 'rate_limited' if any(marker in text for marker in (b'http 429', b'rate limit')) else 'cli_exit'
        raise GitHubReadError(kind, exit_code=str(code))
    return out


def _json(raw: bytes) -> Any:
    try:
        return json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise GitHubReadError('invalid_json') from exc


def _rows(result: Any, key: str) -> list[dict[str, Any]]:
    rows = [row for page in result for row in page[key]]
    if not all(isinstance(row, dict) for row in rows):
        raise GitHubReadError('invalid_response')
    return rows


def _target(target: Mapping[str, str]) -> tuple[str, str, str]:
    repo, pr, head = (target.get(key, '') for key in ('repository', 'pr_number', 'head_sha'))
    if not (_REPO.fullmatch(repo) and not repo.endswith(('/.', '/..')) and _POSITIVE.fullmatch(pr)
            and _SHA.fullmatch(head)):
        raise ValueError('GitHub CI requires repository, numeric pr_number and full head_sha.')
    return repo, pr, head


class GitHubCIObserver:
    def __init__(self, run: Callable[[list[str], float], bytes] = _gh) -> None:
        self.run = run

    def observe(self, target: Mapping[str, str], *, budget: float) -> Observation:
        repo, pr, head = _target(target)
        deadline = monotonic() + budget

        def get(path: str, *, paginate: bool = False) -> Any:
            flags = ['--paginate', '--slurp'] if paginate else []
            return _json(self.run(['api', '--hostname', 'github.com', *flags, f'repos/{repo}/{path}'],
                                  deadline - monotonic()))

        try:
            return self._observe(target, get, deadline)
        except (KeyError, TypeError, AttributeError, GitHubReadError) as exc:
            kind = exc.kind if isinstance(exc, GitHubReadError) else 'invalid_response'
            facts = exc.facts if isinstance(exc, GitHubReadError) else {}
            status = 'rate_limited' if kind == 'rate_limited' else 'retryable'
            return Observation(status, 'github_rate_limited' if status == 'rate_limited' else 'github_unreachable',
                               f'{repo} PR #{pr} ({head}): GitHub read error {kind}.',
                               suggested_action='Check API connectivity, credentials and rate limit.',
                               facts={**facts, 'provider_error': kind, 'repository': repo, 'pr': pr, 'head_sha': head})

    def _observe(self, target: Mapping[str, str], get: Callable[..., Any], deadline: float) -> Observation:
        repo, pr, head = _target(target)
        pull = get(f'pulls/{pr}')
        if str(pull['number']) != pr or pull['head']['sha'] != head:
            return Observation('mid_failed', 'pr_head_changed', 'PR no longer matches the pinned identity.',
                               suggested_action='Trigger a new await for the verified PR head.')
        if pull['draft'] is True:
            return Observation('draft', 'ci_not_triggered', 'PR is still Draft.',
                               suggested_action='Mark the PR Ready and verify the intended CI trigger.')
        checks = _rows(get(f'commits/{head}/check-runs?filter=latest&per_page=100', paginate=True), 'check_runs')
        runs = _rows(get(f'actions/runs?head_sha={head}&event=pull_request&per_page=100', paginate=True),
                     'workflow_runs')
        selected = _current_runs(runs, target, pr, head)
        active = [*_current_checks(checks, selected, target, repo, head), *selected.values()]
        for run in selected.values():
            attempt = run.get('run_attempt', 1)
            if attempt > 1:
                path = f'actions/runs/{run["id"]}/attempts/{attempt}/jobs?per_page=100'
                jobs = _rows(get(path, paginate=True), 'jobs')
                active[:0] = [job for job in jobs if job['head_sha'] == head]
        return self._result(active, repo, deadline)

    def _result(self, rows: list[dict[str, Any]], repo: str, deadline: float) -> Observation:
        if not rows:
            return Observation('not_started', evidence_summary='No check or workflow for the pinned PR head.')
        bad = next((row for row in rows if row.get('conclusion') in _NEGATIVE), None)
        if bad is not None:
            return self._failure(bad, repo, deadline)
        if all(row.get('status') == 'completed' and row.get('conclusion') in _GREEN for row in rows):
            if any(row.get('conclusion') == 'success' for row in rows):
                return Observation('passed', 'ci_passed', f'{len(rows)} workflows/checks completed without failure.')
            return Observation('mid_failed', 'ci_no_success', 'All workflows/checks were skipped or neutral.',
                               suggested_action='Verify the CI trigger and check filters.')
        return Observation('running', evidence_summary='At least one current workflow/check is not complete.')

    def _failure(self, row: dict[str, Any], repo: str, deadline: float) -> Observation:
        name = _clean(str(row['name']))
        url = str(row.get('details_url') or row.get('html_url') or '')
        job = _job(url, repo)
        ref = f'https://github.com/{repo}/actions/runs/{job[0]}/job/{job[1]}' if job else None
        tail = 'Job log unavailable.'
        if job:
            try:
                data = self.run(['api', '--hostname', 'github.com', f'repos/{repo}/actions/jobs/{job[1]}/logs'],
                                min(3, deadline - monotonic()))
                if len(data) >= _LOG_BYTES:
                    # A truncated first line might contain a fragment of a redaction pattern.
                    data = data[-_LOG_BYTES:].partition(b'\n')[2]
                tail = _clean('\n'.join(data.decode(errors='replace').splitlines()[-_LOG_LINES:])) or tail
            except GitHubReadError as exc:
                tail = f'Job log unavailable ({exc.kind}).'
        return Observation('mid_failed', 'ci_mid_failed', f'{name}: {row["conclusion"]}. {tail}', ref,
                           'Inspect the failing check before retrying CI.')


def _job(url: str, repository: str) -> tuple[str, str] | None:
    match = _ACTION_JOB.fullmatch(url)
    if match and match[1].casefold() == repository.casefold():
        return match[2], match[3]
    return None


def _clean(value: str) -> str:
    value = _ANSI.sub('', value)
    return str(redact(''.join(char for char in value if char.isprintable() or char == '\n')))[-_LOG_CHARS:]


def _current_runs(rows: list[dict[str, Any]], target: Mapping[str, str], pr: str,
                  head: str) -> dict[str, dict[str, Any]]:
    selected: dict[str, dict[str, Any]] = {}
    explicit = target.get('run_id')
    since = target.get('not_before', '')  # GitHub UTC ISO 8601, set by a host awaiting a fresh trigger.
    for row in sorted(rows, key=lambda r: r['id'], reverse=True):
        if row['head_sha'] != head or row['event'] != 'pull_request' or row['created_at'] < since:
            continue
        numbers = {str(p['number']) for p in row['pull_requests']}
        if (numbers and pr not in numbers) or (explicit and explicit != str(row['id'])):
            continue
        selected.setdefault(str(row['workflow_id']), row)
    return selected


def _current_checks(rows: list[dict[str, Any]], runs: dict[str, dict[str, Any]], target: Mapping[str, str],
                    repo: str, head: str) -> list[dict[str, Any]]:
    # A rerun can reuse an Actions run id: only its attempt-specific jobs are authoritative.
    ids = {str(row['id']) for row in runs.values() if row.get('run_attempt', 1) == 1}
    latest: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in sorted(rows, key=lambda r: r['id'], reverse=True):
        if row['head_sha'] != head:
            continue
        job = _job(str(row['details_url']), repo)
        app = row['app']['slug']
        if (job and job[0] not in ids) or (not job and (app == 'github-actions' or target.get('run_id'))):
            continue
        if not job and (row.get('started_at') or '') < target.get('not_before', ''):
            continue
        latest.setdefault((app, job[0] if job else '', row['name']), row)
    # Put jobs first so a simultaneously failed workflow cannot hide the job's summary.
    return [*latest.values()]


read_gh_bytes = _gh
decode_gh_json = _json
validate_pr_target = _target
