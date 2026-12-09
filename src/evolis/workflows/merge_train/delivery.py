"""Controlled promotion handoff and post-landing recovery for one train batch."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ...connectors.git.merge_train import revert  # noqa: TID252 - relocatable Hermes payload
from ...ports import PRIMARY_REPO_KEY, NodeExecutor, PullRequest, VcsPort  # noqa: TID252 - relocatable Hermes payload
from .gates import Candidate, verify
from .journal import TrainJournal

__all__ = ['Delivery', 'DeliveryPolicy', 'Landing', 'Proposal']


@dataclass(frozen=True)
class Proposal:
    candidate: Candidate
    branch: str
    version: str

    def __post_init__(self) -> None:
        prefix = f'release-promote-{self.candidate.target}-'
        if not re.fullmatch(re.escape(prefix) + r'[a-z0-9][a-z0-9-]{0,100}', self.branch):
            raise ValueError('Invalid same-repository promotion branch')
        if not re.fullmatch(r'(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:\.[1-9][0-9]*)?', self.version):
            raise ValueError('Invalid promotion version')
        if (self.version.rsplit('.', 1)[0].count('.') > 0) != (self.candidate.target == 'develop'):
            raise ValueError('Version does not match the promotion target')


@dataclass(frozen=True)
class Landing:
    proposal: Proposal
    pull_request: PullRequest
    merge_sha: str


@dataclass(frozen=True)
class DeliveryPolicy:
    verify_landing: Callable[[Landing], None]
    finalize: Callable[[Path, str, str], str]
    verify_proposal: Callable[[Proposal], None] | None = None


class Delivery:
    """Uses an authorized VCS adapter; never merges a protected target itself.

    The hosting adapter must reserve branches create-only and apply the ordinary
    same-repository release policy to PR creation. A landing verifier supplied
    by the promotion host must check exact parents/tree, Ready CI, and tag install.
    """

    def __init__(self, vcs: VcsPort, gate: NodeExecutor, journal: TrainJournal, policy: DeliveryPolicy) -> None:
        self.vcs = vcs
        self.gate = gate
        self.journal = journal
        self.verify_landing = policy.verify_landing
        self.finalize = policy.finalize
        self.verify_proposal = policy.verify_proposal

    def _tip(self, target: str) -> str:
        return self.vcs.resolve_ref(f'refs/heads/{target}', repo_key=PRIMARY_REPO_KEY)

    def _open(self, proposal: Proposal, title: str, body: str) -> PullRequest:
        candidate = proposal.candidate
        if self._tip(candidate.target) != candidate.base:
            raise ValueError('Train proposal base moved; prepare and review again')
        self.vcs.push_branch(proposal.branch, candidate.head, repo_key=PRIMARY_REPO_KEY)
        if self._tip(candidate.target) != candidate.base:
            raise ValueError('Train proposal base moved after branch creation')
        pr = self.vcs.open_pull_request(proposal.branch, candidate.target, title, body, repo_key=PRIMARY_REPO_KEY)
        live = self.vcs.get_pull_request(pr.id, repo_key=PRIMARY_REPO_KEY)
        if (live != pr or pr.head_sha != candidate.head or pr.base_branch != candidate.target
                or pr.state not in {'open', 'draft'}):
            raise ValueError('Could not read back the exact train pull request')
        return pr

    def publish(self, proposal: Proposal, *, authorize: Callable[[Proposal], None]) -> PullRequest:
        if self.verify_proposal is not None:
            self.verify_proposal(proposal)
        authorize(proposal)
        candidate = proposal.candidate
        self.journal.reserve_proposal(proposal.branch, candidate.target, candidate.base, candidate.head)
        pr = self._open(proposal, f'Promote train to {candidate.target} ({proposal.version})', self.journal.run_id)
        self.journal.record('pr_open', {'id': pr.id, 'head': pr.head_sha, 'base': candidate.base,
                                       'target': candidate.target, 'branch': proposal.branch}, previous=2)
        return pr

    def after_landing(self, landing: Landing, rollback_branch: str, rollback_version: str,
                      *, authorize_recovery: Callable[[Proposal], None]) -> PullRequest | None:
        self.verify_landing(landing)
        candidate = landing.proposal.candidate
        landed = Candidate(candidate.target, candidate.base, landing.merge_sha)
        result = verify(self.gate, self.journal.run_id, 'post_merge', landed)
        self.journal.record('post_verified' if result else 'post_failed', {'merge': landed.head}, previous=3,
                            expected=('pr_open', {'id': landing.pull_request.id, 'head': candidate.head,
                                                  'base': candidate.base, 'target': candidate.target,
                                                  'branch': landing.proposal.branch}))
        if result:
            return None
        return self._recover(landed, rollback_branch, rollback_version, authorize_recovery)

    def _recover(self, landed: Candidate, branch: str, version: str,
                 authorize: Callable[[Proposal], None]) -> PullRequest:
        base = self._tip(landed.target)
        tree = self.vcs.create_worktree(f'{landed.head[:24]}-revert', base, repo_key=PRIMARY_REPO_KEY)
        try:
            if tree.base_sha != base:
                raise ValueError('Recovery worktree did not preserve the current target tip')
            revert(tree.path, landed.head)
            head = self.finalize(tree.path, landed.target, base)
        finally:
            self.vcs.remove_worktree(tree, repo_key=PRIMARY_REPO_KEY)
        proposal = Proposal(Candidate(landed.target, base, head), branch, version)
        if self.verify_proposal is not None:
            self.verify_proposal(proposal)
        authorize(proposal)
        self.journal.record('revert_intent', {'merge': landed.head, 'head': head, 'branch': branch}, previous=4)
        pr = self._open(proposal, f'Revert train {landed.head[:12]} ({version})', f'Reverts {landed.head} with -m 1.')
        self.journal.record('revert_pr_open', {'merge': landed.head, 'id': pr.id, 'head': head}, previous=5)
        return pr
