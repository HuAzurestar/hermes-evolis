"""Production local-only train preparation; a pack cannot publish or approve."""

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from evolis.connectors.git.merge_train import finalize_version, package_version
from evolis.connectors.git.workspace import run_git
from evolis.connectors.github.merge_train import GitHubTrainVcs
from evolis.storage.database import Database
from evolis.storage.train_dispatch import DispatchIndex
from evolis.train import admission, single
from evolis.workflows.release_promote.release_policy import REPO
from evolis.workflows.release_promote.release_promotion import select_version

from .dispatch import LandingBlocked, check_admission, requires_native_pack, verify_candidate
from .engine import PreparedBatch, SingleAssembly, StaleTrainBase, Train
from .fleet import Fleet, QueueChanged, QueueSnapshot
from .gates import Candidate
from .journal import TrainJournal
from .local_pack_gate import LocalPackGate
from .prepack import QueuePreparation, prepare_queue_batch, validate_selection
from .sources import source_repository

__all__ = ['LocalPack', 'pack_local']


@dataclass(frozen=True)
class LocalPack:
    pack_id: str
    preparation: QueuePreparation
    version: str | None
    workflow_digest: str | None = None


def _single(snapshot: QueueSnapshot, revision: int, run_ids: tuple[str, ...]) -> None:
    if snapshot.revision != revision:
        raise QueueChanged('Train queue changed; reload and confirm the new revision')
    if len(run_ids) > 1:
        raise LandingBlocked('native_pack_required')
    validate_selection(snapshot, run_ids)


def pack_local(root: Path, fleet: Fleet, revision: int, run_ids: tuple[str, ...],
               *, background: bool = False) -> LocalPack:
    """Prepare a single car only; multi-car work belongs to the native workflow."""
    snapshot = fleet.read()
    _single(snapshot, revision, run_ids)
    admission.single(root, fleet, revision, run_ids[0])
    repo = source_repository(root, run_ids)
    database = Database.for_profile(root)
    execution = root / 'evolis' / 'train' / 'packs'
    vcs = GitHubTrainVcs(repo, execution / 'worktrees', REPO)
    by_id = {node.run_id: node for node in snapshot.state.nodes}
    nodes = tuple(by_id[key] for key in run_ids)

    base = check_admission(root, repo, vcs, nodes) if fleet.storage.target == 'develop' else None
    workflow = single.policy(root) if fleet.storage.target == 'develop' else None
    identity = (fleet.storage.target, str(revision), *run_ids)
    key = sha256('\0'.join(('single.v1', workflow, *identity) if workflow else identity).encode()).hexdigest()
    manifest = DispatchIndex(database).latest_pack(key)
    if cached := _cached_pack(manifest, snapshot, run_ids, (vcs, repo), (base, workflow)):
        if fleet.read().revision != revision:
            raise QueueChanged('Train queue changed during cached pack verification')
        return cached

    def finalize(path: Path, target: str, base: str) -> str:
        return finalize_version(path, select_version(package_version(path, base), target, vcs.fixed_tags()))

    execution.mkdir(mode=0o700, parents=True, exist_ok=True)
    for attempt in range(2):
        if attempt and base is not None:
            base = check_admission(root, repo, vcs, nodes)
        pack_id = uuid4().hex
        evidence = execution / pack_id
        evidence.mkdir(mode=0o700)
        journal = TrainJournal(database, pack_id)
        train = (SingleAssembly(vcs, None, journal, finalize, expected_base=base) if workflow else
                 Train(vcs, LocalPackGate(vcs, evidence), journal, finalize, expected_base=base))
        try:
            preparation = prepare_queue_batch(fleet, train, revision, run_ids, background=background)
        except StaleTrainBase:
            if attempt:
                raise
            continue
        candidate = preparation.result.candidate
        version = package_version(repo, candidate.head) if candidate else None
        saved = LocalPack(pack_id, preparation, version, workflow)
        if candidate is not None:
            _record_manifest(database, repo, snapshot, saved, key)
        return saved
    raise RuntimeError('Train preparation exhausted its local retry')


def _cached_pack(manifest, snapshot: QueueSnapshot, run_ids: tuple[str, ...],
                 host: tuple[GitHubTrainVcs, Path], policy) -> LocalPack | None:
    base, workflow = policy
    if not manifest or (base and manifest.get('base_sha') != base) or requires_native_pack(manifest):
        return None
    try:
        if workflow:
            single.require(manifest, workflow)
            if manifest['queue_revision'] != snapshot.revision or manifest['sources'] != _sources(snapshot, run_ids):
                return None
        verify_candidate(*host, manifest)
    except QueueChanged:
        return None
    candidate = Candidate(manifest['target'], manifest['base_sha'], manifest['head_sha'])
    nodes = {node.run_id: node for node in snapshot.state.nodes}
    prepared = PreparedBatch(candidate, tuple(nodes[run_id].pinned_car() for run_id in run_ids), ())
    return LocalPack(manifest['pack_id'], QueuePreparation(snapshot.revision, run_ids, run_ids, (), prepared),
                     manifest['version'], workflow)


def _sources(snapshot, run_ids):
    nodes = {node.run_id: node for node in snapshot.state.nodes}
    return [dict(run_id=key, branch=car.branch, head_sha=car.head, tag=car.fixed_tag)
            for key in run_ids for car in (nodes[key].pinned_car(),)]


def _record_manifest(database: Database, repo: Path, snapshot: QueueSnapshot, pack: LocalPack, key: str) -> None:
    result = pack.preparation
    candidate = result.result.candidate
    if candidate is None or result.result.blocked or pack.version is None:
        raise ValueError('Only a prepared train candidate can be recorded')
    tree = run_git(repo, 'rev-parse', '--verify', '--end-of-options', candidate.head + '^{tree}', local_only=True)
    nodes = {node.run_id: node for node in snapshot.state.nodes}
    reasons = dict(result.result.ejection_reasons)
    manifest = {
        'pack_id': pack.pack_id, 'queue_revision': result.revision, 'version': pack.version,
        'target': candidate.target, 'base_sha': candidate.base, 'head_sha': candidate.head, 'tree_sha': tree,
        'sources': _sources(snapshot, result.accepted), 'ejected': list(result.ejected),
        'ejection_reasons': {run_id: reasons[nodes[run_id].pinned_car().branch] for run_id in result.ejected},
    }
    if pack.workflow_digest:
        manifest['single'] = single.seal(manifest, pack.workflow_digest)
    DispatchIndex(database).record_pack(pack.pack_id, manifest, cache_key=None if result.ejected else key)
