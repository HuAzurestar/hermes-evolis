"""Production local-only train preparation; a pack cannot publish or approve."""

from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from evolis.connectors.git.merge_train import finalize_version, package_version
from evolis.connectors.github.merge_train import GitHubTrainVcs
from evolis.storage.database import Database
from evolis.workflows.release_promote.release_policy import REPO
from evolis.workflows.release_promote.release_promotion import select_version

from .engine import StaleTrainBase, Train
from .fleet import Fleet, QueueChanged
from .journal import TrainJournal
from .local_pack_gate import LocalPackGate
from .prepack import QueuePreparation, prepare_queue_batch
from .sources import source_repository

__all__ = ['LocalPack', 'pack_local']


@dataclass(frozen=True)
class LocalPack:
    pack_id: str
    preparation: QueuePreparation
    version: str | None


def pack_local(root: Path, fleet: Fleet, revision: int, run_ids: tuple[str, ...]) -> LocalPack:
    """Prepare exactly the selected batch; one stale-target retry starts a new journal."""
    snapshot = fleet.read()
    if snapshot.revision != revision:
        raise QueueChanged('Train queue changed; reload and confirm the new revision')
    if snapshot.state.paused or run_ids not in snapshot.plan.batches:
        raise ValueError('Pack requires a current batch of an unpaused train')
    repo = source_repository(root, run_ids)
    database = Database.for_profile(root)
    execution = root / 'evolis' / 'train' / 'packs'
    execution.mkdir(mode=0o700, parents=True, exist_ok=True)
    vcs = GitHubTrainVcs(repo, execution / 'worktrees', REPO)

    def finalize(path: Path, target: str, base: str) -> str:
        return finalize_version(path, select_version(package_version(path, base), target, vcs.fixed_tags()))

    for attempt in range(2):
        pack_id = uuid4().hex
        evidence = execution / pack_id
        evidence.mkdir(mode=0o700)
        train = Train(vcs, LocalPackGate(vcs, evidence), TrainJournal(database, pack_id), finalize)
        try:
            preparation = prepare_queue_batch(fleet, train, revision, run_ids)
        except StaleTrainBase:
            if attempt:
                raise
            continue
        candidate = preparation.result.candidate
        version = package_version(repo, candidate.head) if candidate else None
        return LocalPack(pack_id, preparation, version)
    raise RuntimeError('Train preparation exhausted its local retry')
