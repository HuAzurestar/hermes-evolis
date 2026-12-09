"""GitHub train transport: remote reads, local preparation, and authorized Drafts only."""

import json
import re
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from http import HTTPStatus
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from urllib.parse import urlencode

from ...connectors.git import workspace  # noqa: TID252 - relocatable Hermes payload
from ...connectors.git.workspace import (  # noqa: TID252 - relocatable Hermes payload
    GitCommandFailure,
    WorkspaceError,
    github_repository,
    require_github_origin,
)
from ...ports import PullRequest, Worktree, validate_repo_key  # noqa: TID252 - relocatable Hermes payload
from .github_delivery import cli_environment

__all__ = ['DraftScope', 'GitHubTrainVcs']

_OID = re.compile('[0-9a-f]{40}')
_BRANCH = re.compile(r'release-promote-(develop|main)-[a-z0-9][a-z0-9-]{0,100}')
_READ_REF = re.compile(r'refs/(?:heads|tags)/[A-Za-z0-9][A-Za-z0-9._/-]{0,179}')
_PR_ID = re.compile('[1-9][0-9]{0,18}')
_RUN_ID = re.compile('[a-z0-9][a-z0-9_-]{0,79}')
_RESERVED = re.compile('con|prn|aux|nul|com[1-9]|lpt[1-9]')
_GIT_CONFIG = ('--no-replace-objects', '-c', 'maintenance.auto=false', '-c', 'gc.auto=0')
_REMOTE_CONFIG = (*_GIT_CONFIG, '-c', 'protocol.allow=never', '-c', 'protocol.https.allow=always',
                  '-c', 'http.followRedirects=false')


@dataclass(frozen=True)
class DraftScope:
    """The exact scope a trusted host must compare with its Delivery approval."""

    repository: str
    branch: str
    target: str
    base_sha: str
    head_sha: str


def _oid(value: object) -> str:
    if not isinstance(value, str) or not _OID.fullmatch(value) or value == '0' * 40:
        raise WorkspaceError('Expected a full GitHub object ID.')
    return value


def _object(value: object) -> dict:
    if not isinstance(value, dict):
        raise WorkspaceError('Invalid GitHub response object.')
    return value


def _promotion_target(branch: str) -> str:
    match = _BRANCH.fullmatch(branch)
    if match is None:
        raise WorkspaceError('Only new release-promote-{develop,main}-* branches may be published.')
    return match[1]


def _api_response(status: int, body: bytes, *, created: bool) -> object:
    if not created and status == HTTPStatus.NOT_FOUND:
        return None
    expected = HTTPStatus.CREATED if created else HTTPStatus.OK
    if status == expected:
        try:
            payload = json.loads(body)
            if payload is not None:
                return payload
        except (ValueError, UnicodeError):
            pass
    raise WorkspaceError('GitHub request failed or was unconfirmed; reconcile any Draft attempt without reposting.')


class GitHubTrainVcs:
    """Single-repo VcsPort, with no writes by default.

    Use a trusted, exclusively controlled source checkout and scratch root. The
    host's verifier must raise unless *this exact* DraftScope has live approval
    (including on the second check before POST). It is not a merge approval.
    Bind API credentials with the existing project_github_scope (or an explicit
    GH_TOKEN/GITHUB_TOKEN environment). No implicit gh account fallback.
    A confirmed create is required before opening a Draft in this instance; after
    an uncertain write, stop and reconcile by reads, not by retrying the write.
    GitHub cannot atomically compare the target SHA during PR creation; movement
    is checked before and after POST, and may leave an unconfirmed Draft to inspect.
    """

    def __init__(self, repo: Path, scratch: Path, repository: str, *,
                 verify_draft: Callable[[DraftScope], None] | None = None) -> None:
        if not github_repository(repository):
            raise WorkspaceError('Expected a canonical GitHub owner/repository.')
        self._repo = repo.resolve(strict=True)
        self._identity = workspace.worktree_identity(self._repo)
        self._scratch = scratch.resolve()
        if self._scratch.is_relative_to(self._repo) or self._scratch.is_relative_to(self._identity[0]):
            raise WorkspaceError('Train scratch must be outside the source worktree and Git directory.')
        self._repository = repository
        self._origin = f'https://github.com/{repository}.git'
        self._pulls = f'repos/{repository}/pulls'
        self._verify_draft = verify_draft
        self._trees: dict[Path, tuple[Worktree, Path]] = {}
        self._attempted_branches: set[str] = set()
        self._pending: dict[str, DraftScope] = {}
        self._check_origin()

    def _check_repo(self) -> None:
        if workspace.worktree_identity(self._repo) != self._identity:
            raise WorkspaceError('Train source repository identity changed.')

    def _check_origin(self) -> None:
        self._check_repo()
        require_github_origin(self._repo, self._origin)

    def _local(self, *args: str, cwd: Path | None = None, config: tuple[str, ...] = ()) -> str:
        return workspace.run_git(cwd or self._repo, *args, local_only=True, config=(*_GIT_CONFIG, *config))

    def _remote(self, *args: str) -> str:
        self._check_origin()
        return workspace.run_git(self._repo, *args, config=_REMOTE_CONFIG)

    def _remote_oid(self, ref: str) -> str | None:
        row = self._remote('ls-remote', '--refs', 'origin', ref)
        if not row:
            return None
        sha, _, name = row.partition('\t')
        if name != ref:
            raise WorkspaceError('Expected one exact remote ref.')
        return _oid(sha)

    def resolve_ref(self, ref: str, *, repo_key: str) -> str:
        validate_repo_key(repo_key)
        name = ref.removesuffix('^{commit}')
        is_tag = name.startswith('refs/tags/')
        if not _READ_REF.fullmatch(name) or (name != ref and not is_tag):
            raise WorkspaceError('Expected a fully qualified branch or fixed tag ref.')
        self._local('check-ref-format', name)
        sha = self._remote_oid(name)
        if sha is None:
            raise WorkspaceError('The exact remote train ref is missing.')
        try:
            self._local('cat-file', '-t', sha)
        except GitCommandFailure:
            # Fetch the advertised OID, not a ref that could have moved. Do not
            # write FETCH_HEAD or populate local/remote-tracking refs or tags.
            self._remote('fetch', '--no-tags', '--no-prune', '--no-write-fetch-head', '--no-recurse-submodules',
                         '--refmap=', 'origin', sha)
        return self._commit(sha, direct=not is_tag)

    def fixed_tags(self) -> frozenset[str]:
        tags = set()
        for row in self._remote('ls-remote', '--tags', '--refs', 'origin').splitlines():
            sha, _, ref = row.partition('\t')
            _oid(sha)
            if not ref.startswith('refs/tags/'):
                raise WorkspaceError('Invalid remote tag listing.')
            tags.add(ref.removeprefix('refs/tags/'))
        return frozenset(tags)

    def _commit(self, sha: str, *, direct: bool = True) -> str:
        actual = _oid(self._local('rev-parse', '--verify', '--end-of-options', f'{_oid(sha)}^{{commit}}'))
        if direct and actual != sha:
            raise WorkspaceError('Expected a direct commit ID, not a tag.')
        return actual

    def create_worktree(self, run_id: str, base_sha: str, *, repo_key: str) -> Worktree:
        validate_repo_key(repo_key)
        if not _RUN_ID.fullmatch(run_id) or _RESERVED.fullmatch(run_id):
            raise WorkspaceError('Invalid train worktree ID.')
        self._check_repo()
        self._commit(base_sha)
        self._scratch.mkdir(parents=True, exist_ok=True)
        if self._scratch.resolve(strict=True) != self._scratch:
            raise WorkspaceError('Train scratch root changed.')
        path = self._scratch / run_id
        path.mkdir()  # Exclusive reservation; refuse an existing path, even if empty.
        tree = Worktree(path, base_sha)
        try:
            self._local('worktree', 'add', '--detach', '--no-checkout', '--', str(path), base_sha)
        except GitCommandFailure:
            if not any(path.iterdir()):
                path.rmdir()
            raise
        common, git_dir = workspace.worktree_identity(path)
        if common != self._identity[0]:
            raise WorkspaceError('New train worktree has a different repository identity.')
        self._trees[path] = (tree, git_dir)
        try:
            config = tuple(workspace.local_checkout_config(path))
            self._local('read-tree', '--reset', '-u', base_sha, cwd=path, config=config)
            head = self._local('rev-parse', '--verify', 'HEAD', cwd=path)
            registered = self._local('worktree', 'list', '--porcelain', '-z')
            if head != base_sha or f'worktree {path}\0HEAD {base_sha}\0detached\0' not in registered:
                raise WorkspaceError('New train worktree is not detached at the exact base.')
        except (OSError, WorkspaceError):
            self.remove_worktree(tree, repo_key=repo_key)
            raise
        return tree

    def remove_worktree(self, worktree: Worktree, *, repo_key: str) -> None:
        validate_repo_key(repo_key)
        self._check_repo()
        path = worktree.path
        entry = self._trees.get(path)
        if entry is None or entry[0] is not worktree:
            raise WorkspaceError('Train adapter does not own this worktree.')
        if path.resolve(strict=True) != path or workspace.worktree_identity(path) != (self._identity[0], entry[1]):
            raise WorkspaceError('Owned train worktree identity changed.')
        if self._local('ls-files', '--others', '--ignored', '--exclude-standard', '-z', cwd=path):
            raise WorkspaceError('Owned train worktree contains ignored files; refusing to remove it.')
        self._local('worktree', 'remove', '--', str(path))  # Never force on dirty data.
        del self._trees[path]

    def _approve(self, scope: DraftScope) -> None:
        if self._verify_draft is None or self._verify_draft(scope) is not None:
            raise WorkspaceError('Train Draft writes require an exact live host approval.')

    def push_branch(self, branch: str, head_sha: str, *, repo_key: str) -> None:
        validate_repo_key(repo_key)
        target = _promotion_target(branch)
        if self._verify_draft is None or branch in self._attempted_branches:
            raise WorkspaceError('No Draft authorization or branch creation already attempted; do not replay.')
        self._check_repo()
        self._commit(head_sha)
        ref = f'refs/heads/{branch}'
        base = self._remote_oid(f'refs/heads/{target}')
        if base is None or self._remote_oid(ref) is not None:
            raise WorkspaceError('Expected an existing target and a fresh promotion branch.')
        scope = DraftScope(self._repository, branch, target, base, head_sha)
        self._approve(scope)
        self._attempted_branches.add(branch)
        # The empty lease requires the old OID to be zero: a concurrent nonzero
        # ref cannot be overwritten. Git can report an identical racing head as
        # up-to-date, so require the new-ref flag, not merely exit status zero.
        try:
            updated = self._remote('push', '--porcelain', '--no-mirror', '--no-follow-tags', '--no-signed',
                                   '--no-push-option', '--recurse-submodules=no', f'--force-with-lease={ref}:',
                                   'origin', f'{head_sha}:{ref}')
        except GitCommandFailure:
            raise WorkspaceError('Could not confirm create-only push; reconcile without retrying.') from None
        rows = [line.split('\t')[:2] for line in updated.splitlines() if '\t' in line]
        if rows != [['*', f'{head_sha}:{ref}']]:
            raise WorkspaceError('Could not confirm create-only push; reconcile without retrying.')
        self._check_scope(scope)
        self._pending[branch] = scope

    def _check_scope(self, scope: DraftScope) -> None:
        if (self._remote_oid(f'refs/heads/{scope.branch}') != scope.head_sha
                or self._remote_oid(f'refs/heads/{scope.target}') != scope.base_sha):
            raise WorkspaceError('The exact train head or target moved; reconcile before proceeding.')

    def _api(self, path: str, body: dict | None = None) -> object:
        self._check_origin()
        env = cli_environment('gh')
        token = env.get('GH_TOKEN') or env.get('GITHUB_TOKEN')
        if not token or not token.isascii() or any(c.isspace() or not c.isprintable() for c in token):
            raise WorkspaceError('An explicit GitHub API credential is required.')
        headers = {'Authorization': f'Bearer {token}', 'Accept': 'application/vnd.github+json',
                   'User-Agent': 'Evolis-Merge-Train', 'X-GitHub-Api-Version': '2022-11-28'}
        if body is not None:
            headers['Content-Type'] = 'application/json'
        try:
            # This transport uses one fixed HTTPS host and does not follow redirects.
            with closing(HTTPSConnection('api.github.com', timeout=30)) as connection:
                connection.request('GET' if body is None else 'POST', f'/{path}',
                                   body=None if body is None else json.dumps(body).encode(), headers=headers)
                response = connection.getresponse()
                return _api_response(response.status, response.read(), created=body is not None)
        except (OSError, HTTPException):
            pass  # Do not attach raw transport exceptions to a user-facing error.
        raise WorkspaceError('GitHub request could not be confirmed; do not replay a write.')

    def _parse_pr(self, payload: object) -> tuple[PullRequest, str, str]:
        row = _object(payload)
        number = row.get('number')
        if type(number) is not int or not _PR_ID.fullmatch(str(number)):
            raise WorkspaceError('Invalid GitHub pull request number.')
        head, base = _object(row.get('head')), _object(row.get('base'))
        if any(_object(side.get('repo')).get('full_name') != self._repository for side in (head, base)):
            raise WorkspaceError('GitHub pull request is not scoped to the exact repository.')
        branch = head.get('ref')
        if not isinstance(branch, str):
            raise WorkspaceError('Invalid GitHub pull request head branch.')
        target = _promotion_target(branch)
        if target != base.get('ref'):
            raise WorkspaceError('GitHub pull request does not match the train topology.')
        state, draft = row.get('state'), row.get('draft')
        if state not in ('open', 'closed') or type(draft) is not bool:
            raise WorkspaceError('Invalid GitHub pull request state.')
        if state == 'open' and draft:
            state = 'draft'
        url = f'https://github.com/{self._repository}/pull/{number}'
        pr = PullRequest(str(number), url, _oid(head.get('sha')), target, state)
        return pr, branch, _oid(base.get('sha'))

    def _check_draft(self, payload: object, scope: DraftScope, body: str) -> PullRequest:
        pr, branch, base = self._parse_pr(payload)
        exact = (scope.branch, scope.target, scope.base_sha, scope.head_sha, 'draft')
        if (branch, pr.base_branch, base, pr.head_sha, pr.state) != exact or _object(payload).get('body') != body:
            raise WorkspaceError('Could not verify the exact open Draft; reconcile without reposting.')
        return pr

    def open_pull_request(self, head_branch: str, base_branch: str, title: str, body: str, *,
                          repo_key: str) -> PullRequest:
        validate_repo_key(repo_key)
        scope = self._pending.pop(head_branch, None)
        if scope is None or _promotion_target(head_branch) != base_branch:
            raise WorkspaceError('Need a confirmed create-only push for this exact Draft scope.')
        query = urlencode({'state': 'all', 'head': f'{self._repository.split("/")[0]}:{head_branch}', 'per_page': 1})
        if self._api(f'{self._pulls}?{query}') != []:
            raise WorkspaceError('Promotion branch already has a PR or lookup was unconfirmed.')
        self._check_scope(scope)
        self._approve(scope)

        created = self._api(self._pulls, {'head': head_branch, 'base': base_branch, 'title': title, 'body': body,
                                         'draft': True, 'maintainer_can_modify': False})
        pr = self._check_draft(created, scope, body)
        live = self._check_draft(self._api(f'{self._pulls}/{pr.id}'), scope, body)
        if live != pr:
            raise WorkspaceError('GitHub did not read back the created Draft; reconcile without reposting.')
        self._check_scope(scope)
        return live

    def get_pull_request(self, pull_request_id: str, *, repo_key: str) -> PullRequest | None:
        validate_repo_key(repo_key)
        if not _PR_ID.fullmatch(pull_request_id):
            raise WorkspaceError('Expected a numeric GitHub pull request ID.')
        row = self._api(f'{self._pulls}/{pull_request_id}')
        if row is None:
            return None
        pr, _, _ = self._parse_pr(row)
        if pr.id != pull_request_id:
            raise WorkspaceError('GitHub returned a different pull request.')
        return pr

    def merge_pull_request(self, pull_request_id: str, expected_head_sha: str, *, repo_key: str) -> str:
        del pull_request_id, expected_head_sha  # Neither parameter can grant merge authority.
        validate_repo_key(repo_key)
        raise WorkspaceError('Train GitHub transport cannot merge; use the normal protected landing flow.')

    def read_landed_rollback(self, pull_request_id: str, scope: DraftScope, *, repo_key: str) -> str:
        """Confirm that the protected target is at the exact rollback tree; make no remote writes."""
        validate_repo_key(repo_key)
        if not _PR_ID.fullmatch(pull_request_id):
            raise WorkspaceError('Expected a numeric rollback PR number.')
        row = _object(self._api(f'{self._pulls}/{pull_request_id}'))
        pr, branch, _base = self._parse_pr(row)
        if (scope.repository, scope.branch, scope.target, scope.head_sha) != (
            self._repository, branch, pr.base_branch, pr.head_sha,
        ) or pr.id != pull_request_id or pr.state != 'closed' or row.get('merged') is not True:
            raise WorkspaceError('The exact rollback PR has not been verified as merged.')
        merged = _oid(row.get('merge_commit_sha'))
        if self.resolve_ref(f'refs/heads/{scope.target}', repo_key=repo_key) != merged:
            raise WorkspaceError('The target is not at the exact rollback merge.')
        parent = self._local('rev-parse', '--verify', merged + '^1')
        expected_tree = self._local('rev-parse', '--verify', _oid(scope.head_sha) + '^{tree}')
        if parent != scope.base_sha or self._local('rev-parse', '--verify', merged + '^{tree}') != expected_tree:
            raise WorkspaceError('The rollback merge base or tree does not match the recorded candidate.')
        return merged
