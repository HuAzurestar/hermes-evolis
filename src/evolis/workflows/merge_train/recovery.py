"""Prepare a rollback of a failed train without writing any remote ref."""

from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from ...connectors.git.merge_train import (  # noqa: TID252 - relocatable Hermes payload
    finalize_version,
    package_version,
    revert,
)
from ...connectors.git.workspace import WorkspaceError  # noqa: TID252 - relocatable Hermes payload
from ...connectors.github.github_delivery import project_github_scope  # noqa: TID252 - relocatable Hermes payload
from ...connectors.github.merge_train import DraftScope, GitHubTrainVcs  # noqa: TID252 - relocatable Hermes payload
from ...core.run_store import RunStore  # noqa: TID252 - relocatable Hermes payload
from ...ports import PRIMARY_REPO_KEY, VcsPort  # noqa: TID252 - relocatable Hermes payload
from ...storage.train_dispatch import DispatchIndex  # noqa: TID252 - relocatable Hermes payload
from ..release_promote import release_promotion  # noqa: TID252 - relocatable Hermes payload
from ..release_promote.release_policy import REPO  # noqa: TID252 - relocatable Hermes payload
from . import sources
from .delivery import Proposal
from .fleet import Fleet, QueueChanged
from .gates import Candidate

__all__ = ['FailedLanding', 'prepare_recovery', 'reconcile_rollback']


@dataclass(frozen=True)
class FailedLanding:
    pack_id: str
    merge_sha: str
    fixed_tag: str


def prepare_recovery(vcs: VcsPort, landing: FailedLanding, tags: Collection[str]) -> Proposal:
    target = 'develop'
    key = PRIMARY_REPO_KEY
    fixed = f'refs/tags/{landing.fixed_tag}^{{commit}}'
    ref = f'refs/heads/{target}'
    if vcs.resolve_ref(fixed, repo_key=key) != landing.merge_sha:
        raise ValueError('Failed train tag no longer points to the exact landed merge')
    base = vcs.resolve_ref(ref, repo_key=key)
    tree = vcs.create_worktree('recovery-' + uuid4().hex, base, repo_key=key)
    try:
        if tree.base_sha != base:
            raise ValueError('Rollback worktree did not preserve the pinned target')
        version = release_promotion.select_version(package_version(tree.path, base), target, tags)
        revert(tree.path, landing.merge_sha)
        head = finalize_version(tree.path, version)
    finally:
        vcs.remove_worktree(tree, repo_key=key)
    if vcs.resolve_ref(ref, repo_key=key) != base or vcs.resolve_ref(fixed, repo_key=key) != landing.merge_sha:
        raise ValueError('Rollback inputs moved during preparation; a fresh candidate is required')
    return Proposal(Candidate(target, base, head), f'release-promote-develop-revert-{landing.pack_id}', version)


def reconcile_rollback(root: Path, fleet: Fleet, revision: int, selection: tuple[str, str]) -> dict[str, Any]:
    pack_id, pull_request = selection
    target = fleet.storage.target
    view = fleet.read()
    if target != 'develop' or view.revision != revision or not view.state.paused:
        raise QueueChanged('Reload the paused develop train before confirming rollback')
    active = DispatchIndex(fleet.storage.database).current(target)
    if not active or active['pack_id'] != pack_id or active['phase'] != 'post_smoke_failed':
        raise QueueChanged('No matching failed train dispatch')
    proposal = active['smoke'].get('recovery', {}).get('proposal')
    if not proposal:
        raise QueueChanged('No exact rollback candidate was recorded for this train')
    repo = sources.source_repository(root, tuple(source['run_id'] for source in active['sources']))
    scope = DraftScope(REPO, proposal['branch'], target, proposal['base_sha'], proposal['head_sha'])
    owner = RunStore(root).read(active['promotion_run_id'])
    try:
        with project_github_scope(owner):
            vcs = GitHubTrainVcs(repo, root / 'evolis' / 'train' / 'packs' / 'worktrees', REPO)
            merged = vcs.read_landed_rollback(pull_request, scope, repo_key=PRIMARY_REPO_KEY)
    except WorkspaceError as exc:
        raise QueueChanged(str(exc)) from exc
    return fleet.recover_dispatch(active, revision, {'pull_request': pull_request, 'merge_sha': merged})
