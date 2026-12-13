"""Read-only, attempt-pinned observations of promotion Release CI and CD."""

import re
from collections.abc import Callable, Mapping
from time import monotonic
from typing import Any

from ...core.await_engine import Observation  # noqa: TID252 - relocatable Hermes payload
from .ci_observer import GitHubReadError, decode_gh_json, read_gh_bytes, validate_pr_target

__all__ = ['READY_CI', 'FIXED_CD', 'READY_TITLE', 'ReleaseObserver', 'select_ready_run']

READY_CI = 'release_ready_ci'
FIXED_CD = 'release_fixed_cd'
READY_TITLE = 'Evolis Release CI: ready_for_review'
_SHA = re.compile(r'[0-9a-f]{40}')


def select_ready_run(rows, target):
    """Use one selector for observation, landing and merge retry; never substitute an edited run."""
    def linked(pr):
        return (str(pr['number']) == target['pr_number'] and pr['head']['sha'] == target['head_sha']
                and pr['base']['ref'] == target['base_branch'] and pr['base']['sha'] == target['base_sha'])

    candidates = (row for row in rows if row['event'] == 'pull_request' and row['head_sha'] == target['head_sha']
                  and type(row['id']) is int and row['id'] > int(target['ready_after'])
                  and row.get('display_title') == READY_TITLE and any(map(linked, row['pull_requests'])))
    if pinned := target.get('actions_run_id'):
        selected = next((r for r in candidates if str(r['id']) == pinned), None)
    else:
        selected = min(candidates, key=lambda r: r['id'], default=None)
    if selected is None or type(selected.get('run_attempt')) is not int or selected['run_attempt'] < 1:
        return None
    if pinned and str(selected['run_attempt']) != target.get('actions_attempt'):
        return None
    return selected


class ReleaseObserver:
    def __init__(self, kind: str, run: Callable[[list[str], float], bytes] = read_gh_bytes) -> None:
        if kind not in (READY_CI, FIXED_CD):
            raise ValueError('Unknown promotion Await kind.')
        self.kind = kind
        self.run = run

    def observe(self, target: Mapping[str, str], *, budget: float) -> Observation:
        repo, pr, head = validate_pr_target(target)
        deadline = monotonic() + budget
        ci = self.kind == READY_CI
        workflow, event = ('release-ci.yml', 'pull_request') if ci else ('release-cd.yml', 'push')
        sha = head if ci else target['merge_sha']
        if not _SHA.fullmatch(sha):
            raise ValueError('Release Await requires the exact operation SHA.')

        def get(path: str) -> Any:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise GitHubReadError('timeout')
            return decode_gh_json(self.run(['api', '--hostname', 'github.com', f'repos/{repo}/{path}'], remaining))

        try:
            if failure := self._pull_failure(get(f'pulls/{pr}'), target, pr, head, sha):
                return failure
            payload = get(f'actions/workflows/{workflow}/runs?event={event}&head_sha={sha}&per_page=100')
            return self._result(self._select(payload, target, sha, event), target, repo, workflow, sha)
        except (AttributeError, GitHubReadError, KeyError, TypeError) as exc:
            kind = exc.kind if isinstance(exc, GitHubReadError) else 'invalid_response'
            retry = 'rate_limited' if kind == 'rate_limited' else 'retryable'
            return Observation(retry, 'github_rate_limited' if retry == 'rate_limited' else 'github_unreachable',
                               f'{workflow} read failed for {repo} PR #{pr}: {kind}.',
                               suggested_action='Check GitHub availability and the original Run before retrying.',
                               facts={'provider_error': kind})

    def _pull_failure(self, pull, target, pr, head, sha):
        ci = self.kind == READY_CI
        if str(pull['number']) != pr or pull['head']['sha'] != head:
            return self._failure('pr_head_changed', 'Exact PR head no longer matches.')
        if pull['base']['ref'] != target['base_branch'] or (ci and pull['base']['sha'] != target['base_sha']):
            return self._failure('pr_base_changed', 'Exact PR base no longer matches.')
        if ci and (pull['draft'] is not False or pull['state'] != 'open'):
            return self._failure('pr_no_longer_ready', 'The pinned PR is no longer open and Ready.')
        if not ci and (pull['merged'] is not True or pull['merge_commit_sha'] != sha):
            return self._failure('merge_identity_changed', 'The pinned PR no longer identifies this merge.')
        return None

    def _select(self, payload, target, sha, event):
        rows = payload['workflow_runs']
        if not isinstance(rows, list) or payload['total_count'] != len(rows):
            raise GitHubReadError('incomplete_workflow_history')
        if self.kind == READY_CI:
            return select_ready_run(rows, target)
        candidates = [row for row in rows if row['event'] == event and row['head_sha'] == sha
                      and row['head_branch'] == target['base_branch']]
        if pinned := target.get('actions_run_id'):
            return next((r for r in candidates if (str(r['id']), str(r['run_attempt'])) ==
                         (pinned, target['actions_attempt'])), None)
        return min(candidates, key=lambda r: r['id'], default=None)

    def _result(self, row, target, repo, workflow, sha):
        if row is None:
            if 'actions_run_id' in target:
                return self._failure('check_attempt_changed', 'The pinned Actions run or attempt changed.')
            return Observation('not_started', evidence_summary=f'No matching {workflow} run for {sha}.')
        ci = self.kind == READY_CI
        identity = {'actions_run_id': str(row['id']), 'actions_attempt': str(row['run_attempt'])}
        link = f'https://github.com/{repo}/actions/runs/{row["id"]}/attempts/{row["run_attempt"]}'
        if row['status'] != 'completed':
            return Observation('running', evidence_summary=f'{workflow} runs on {sha}.', logs_ref=link,
                               identity=identity)
        if row['conclusion'] != 'success':
            return Observation('mid_failed', 'ci_failed' if ci else 'cd_failed',
                               f'{workflow} did not succeed for {sha}.', link,
                               'Inspect the pinned workflow attempt; no write was authorized.', identity=identity)
        return Observation('passed', 'ci_passed' if ci else 'cd_passed', f'{workflow} succeeded for {sha}.', link,
                           'Read back the original landing under its existing approval gates.', identity=identity)

    @staticmethod
    def _failure(cause: str, detail: str) -> Observation:
        return Observation('mid_failed', cause, detail,
                           suggested_action='Read back the original landing and reconcile the exact candidate.')
