"""Prepare a rollback of a failed train without writing any remote ref."""

from collections.abc import Collection
from dataclasses import dataclass
from uuid import uuid4

from ...connectors.git.merge_train import (  # noqa: TID252 - relocatable Hermes payload
    finalize_version,
    package_version,
    revert,
)
from ...ports import PRIMARY_REPO_KEY, VcsPort  # noqa: TID252 - relocatable Hermes payload
from ..release_promote import release_promotion  # noqa: TID252 - relocatable Hermes payload
from .delivery import Proposal
from .gates import Candidate

__all__ = ['FailedLanding', 'prepare_recovery']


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
