"""Connect a controlled promotion host to the train engine and GitHub adapter."""

from collections.abc import Callable, Collection
from dataclasses import dataclass
from pathlib import Path

from evolis.connectors.git.merge_train import finalize_version, package_version
from evolis.connectors.github.merge_train import DraftScope, GitHubTrainVcs
from evolis.ports import NodeExecutor
from evolis.storage.database import Database
from evolis.workflows.release_promote.release_policy import REPO, release_plan
from evolis.workflows.release_promote.release_promotion import select_version

from .delivery import Delivery, DeliveryPolicy, Landing, Proposal
from .engine import Train
from .journal import TrainJournal

__all__ = ['PromotionHost', 'ReleaseTrain']


@dataclass(frozen=True)
class PromotionHost:
    gate: NodeExecutor
    fixed_tags: Callable[[], Collection[str]]
    verify_draft: Callable[[DraftScope], None]
    verify_landing: Callable[[Landing], None]


class ReleaseTrain:
    """Explicit entry point: verification and approval are owned by the host.

    No CLI or automatic scheduler starts the train. The host must serialize
    protected landings and verify Ready CI, parents, tree, tag and install before
    submitting a landing. This entry point never merges a GitHub PR itself.
    """

    def __init__(self, repo: Path, scratch: Path, database: Database, train_id: str, host: PromotionHost) -> None:
        self.repo = repo
        self.host = host
        journal = TrainJournal(database, train_id)
        vcs = GitHubTrainVcs(repo, scratch, REPO, verify_draft=host.verify_draft)
        self.train = Train(vcs, host.gate, journal, self._finalize)
        policy = DeliveryPolicy(host.verify_landing, self._finalize, self.verify_proposal)
        self.delivery = Delivery(vcs, host.gate, journal, policy)

    def _finalize(self, path: Path, target: str, base: str) -> str:
        version = select_version(package_version(path, base), target, self.host.fixed_tags())
        return finalize_version(path, version)

    def verify_proposal(self, proposal: Proposal) -> None:
        """Check the actual committed version against existing release rules."""
        target = proposal.candidate.target
        old = package_version(self.repo, proposal.candidate.base)
        new = package_version(self.repo, proposal.candidate.head)
        tags = self.host.fixed_tags()
        if new != proposal.version or new != select_version(old, target, tags):
            raise ValueError('Train proposal does not contain the next legal version')
        owner = {'full_name': REPO}
        release_plan({'head': {'ref': proposal.branch, 'repo': owner},
                      'base': {'ref': target, 'repo': owner}}, old, new)
