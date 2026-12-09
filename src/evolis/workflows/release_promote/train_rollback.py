"""Publish only the conditional rollback Draft covered by the native landing grant."""

from pathlib import Path
from urllib.parse import urlencode

from ...connectors.git.workspace import WorkspaceError  # noqa: TID252 - relocatable Hermes payload
from ...connectors.github import github_delivery as gh  # noqa: TID252 - relocatable Hermes payload
from ...connectors.github.merge_train import GitHubTrainVcs  # noqa: TID252 - relocatable Hermes payload
from ...ports import PRIMARY_REPO_KEY  # noqa: TID252 - relocatable Hermes payload
from .release_policy import REPO
from .train_binding import guard_train_claim
from .train_landing import complete_train_landing

__all__ = ['complete_landing', 'promotion_authorizers', 'rollback_draft']


def promotion_authorizers(root, snapshot, prepared, authorize):
    plan, guarded = guard_train_claim(root, snapshot, prepared, authorize)
    return plan, guarded, authorize


def complete_landing(root, snapshot, cwd, landing, authorization):
    authorize, approval, tag_commit = authorization
    candidate, merged, plan = landing
    facts = {**candidate, 'ready': True, 'state': 'landing_verified', 'merge_sha': merged,
             'fixed_tag': plan['version'], 'channel_points_to_merge': tag_commit(cwd, plan['alias']) == merged}
    result = complete_train_landing(root, snapshot, cwd, facts)
    proposal = (result.get('train_smoke') or {}).get('recovery', {}).get('proposal')
    if not proposal:
        return result

    def scoped(**kwargs):
        if approval(snapshot, 'merge', facts) is not None:
            raise WorkspaceError('Rollback Draft requires the live conditional landing grant')
        return authorize(**kwargs)

    permitted = scoped if approval(snapshot, 'merge', facts) is None else None
    rollback = rollback_draft(root, cwd, facts, proposal, (permitted, tag_commit))
    return {**result, 'rollback': rollback}


def _read(cwd, proposal, marker):
    query = urlencode({'state': 'all', 'head': f'{REPO.split("/")[0]}:{proposal["branch"]}', 'per_page': 2})
    rows = gh._gh(cwd, f'repos/{REPO}/pulls?{query}')
    if rows == []:
        return None
    if not isinstance(rows, list) or len(rows) != 1 or type(rows[0].get('number')) is not int:
        raise WorkspaceError('Rollback Draft lookup is ambiguous')
    number = rows[0]['number']
    pr = gh._gh(cwd, f'repos/{REPO}/pulls/{number}')
    if (pr['head']['sha'] != proposal['head_sha'] or pr['head']['ref'] != proposal['branch']
            or pr['base']['ref'] != 'develop' or pr['state'] != 'open' or pr['draft'] is not True
            or pr['base']['sha'] != proposal['base_sha'] or pr['body'] != marker
            or any((pr[side].get('repo') or {}).get('full_name') != REPO for side in ('head', 'base'))):
        raise WorkspaceError('Rollback PR is not the exact open Draft; reconcile without reposting')
    return {'state': 'rollback_draft_open', 'pr_url': f'https://github.com/{REPO}/pull/{number}'}


def rollback_draft(root: Path, cwd: Path, facts: dict, proposal: dict, authorization: tuple) -> dict:
    authorize, tag_commit = authorization
    pack = facts['train']['pack_id']
    marker = (f'Reverts train `{pack}` merge `{facts["merge_sha"]}` with `git revert -m 1` '
              f'after fixed-tag `{facts["fixed_tag"]}` smoke failed. '
              'Draft only. Separate human approval is required to merge.')
    if receipt := _read(cwd, proposal, marker):
        return receipt
    if gh._remote(cwd, f'refs/heads/{proposal["branch"]}') is not None:
        return {'state': 'rollback_write_uncertain', 'branch': proposal['branch']}
    if authorize is None:
        return {'state': 'rollback_draft_not_authorized'}

    def verify(scope):
        if (scope.branch, scope.target, scope.base_sha, scope.head_sha) != (
            proposal['branch'], 'develop', proposal['base_sha'], proposal['head_sha'],
        ) or tag_commit(cwd, facts['fixed_tag']) != facts['merge_sha']:
            raise WorkspaceError('Rollback scope changed')
        authorize()

    vcs = GitHubTrainVcs(cwd, root / 'evolis' / 'train' / 'packs' / 'worktrees', REPO, verify_draft=verify)
    key = PRIMARY_REPO_KEY
    head = proposal['head_sha']
    authorize(reserve=True, write_key='rollback-push:' + pack)
    vcs.push_branch(proposal['branch'], head, repo_key=key)
    authorize(reserve=True, write_key='rollback-draft:' + pack)
    vcs.open_pull_request(proposal['branch'], 'develop', f'Revert failed train {pack[:12]}', marker, repo_key=key)
    return _read(cwd, proposal, marker) or {'state': 'rollback_write_uncertain', 'branch': proposal['branch']}
