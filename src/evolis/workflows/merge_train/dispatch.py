"""Freeze a prepared pack as an exact local handoff, never as an approval."""

import re
from pathlib import Path
from typing import Any

from ...connectors.git.merge_train import landing_in_history  # noqa: TID252 - relocatable Hermes payload
from ...connectors.git.workspace import run_git  # noqa: TID252 - relocatable Hermes payload
from ...connectors.github.merge_train import GitHubTrainVcs  # noqa: TID252 - relocatable Hermes payload
from ...core.run_store import RunStore  # noqa: TID252 - relocatable Hermes payload
from ...core.session_binding import terminal_state  # noqa: TID252 - relocatable Hermes payload
from ...ports import PRIMARY_REPO_KEY  # noqa: TID252 - relocatable Hermes payload
from ...storage.database import Database  # noqa: TID252 - relocatable Hermes payload
from ...storage.train_dispatch import DispatchIndex  # noqa: TID252 - relocatable Hermes payload
from ...storage.train_queue import QueueStorage  # noqa: TID252 - relocatable Hermes payload
from ...train import admission, reservation, single  # noqa: TID252 - relocatable Hermes payload
from ..release_promote.release_policy import REPO  # noqa: TID252 - relocatable Hermes payload
from . import reconciliation, sources
from .fleet import Fleet, QueueChanged, QueueSnapshot
from .queue import RunNode

__all__ = ['LandingBlocked', 'check_dispatch_live', 'live_train_base', 'release_cancelled', 'release_terminal',
           'reserve_dispatch',
           'verify_candidate', 'check_admission', 'register_source', 'check_batch', 'requires_native_pack',
           'verify_reservation']

_PACK_ID = re.compile(r'[a-f0-9]{32}')


class LandingBlocked(QueueChanged):
    """The live landing gate rejected a prepared pack; message is operator-safe."""


def source_repository(root: Path, run_ids: tuple[str, ...]) -> Path:
    """Keep the dispatch lookup point without resolving sources during cold imports."""
    return sources.source_repository(root, run_ids)


def requires_native_pack(manifest: dict[str, Any]) -> bool:
    """Even a single survivor from an unreviewed local ejection is not a fresh single-car pack."""
    return (len(manifest['sources']) != 1 or 'pack_run_id' in manifest or 'manifest_digest' in manifest
            or bool(manifest.get('ejected') or manifest.get('ejection_reasons')))


def _require_unlanded(root, repo, vcs, source, base):
    proof, _ = reconciliation.check_source_landing(root, repo, vcs, source, base)
    if proof.landing_sha:
        raise LandingBlocked(f"Dispatch blocked: {source['run_id']} already landed at {proof.landing_sha}; "
                             'review train reconcile before preparing a fresh pack')
    if proof.method != 'disjoint_delivery_history':
        raise LandingBlocked(f"Dispatch blocked: {source['run_id']} landing is unverified ({proof.method})")


def check_admission(root: Path, repo: Path, vcs: GitHubTrainVcs, nodes: tuple[RunNode, ...]) -> str:
    """Fence a single develop tip before admission, scheduling or preparation. Never acknowledge a landing."""
    try:
        base = vcs.resolve_ref('refs/heads/develop', repo_key=PRIMARY_REPO_KEY)
        for node in nodes:
            car = node.pinned_car()
            source = {'run_id': node.run_id, 'branch': car.branch, 'head_sha': car.head, 'tag': car.fixed_tag}
            _require_unlanded(root, repo, vcs, source, base)
        if vcs.resolve_ref('refs/heads/develop', repo_key=PRIMARY_REPO_KEY) != base:
            raise LandingBlocked('Train target advanced during admission; recheck the new target')
        return base
    except (OSError, ValueError, KeyError) as exc:
        raise LandingBlocked('Train admission requires exact source and target history') from exc


def check_batch(root: Path, nodes: tuple[RunNode, ...]) -> str:
    repo = source_repository(root, tuple(node.run_id for node in nodes))
    vcs = GitHubTrainVcs(repo, root / 'evolis' / 'train' / 'packs' / 'worktrees', REPO)
    return check_admission(root, repo, vcs, nodes)


def register_source(root: Path, target: str, run_id: str, *, priority: int = 0, no_pack: bool = False) -> RunNode:
    node = sources.register_source(root, target, run_id, priority=priority, no_pack=no_pack)
    if target == 'develop' and node.status == 'completed':
        check_batch(root, (node,))
    return node


def release_cancelled(root: Path, fleet: Fleet, revision: int, pack_id: str) -> dict[str, Any]:
    return release_terminal(root, fleet, revision, pack_id, cancelled_only=True)


def release_terminal(root, fleet, revision, pack_id, *, cancelled_only=False):
    target = fleet.storage.target
    index = DispatchIndex(fleet.storage.database)
    active = index.current(target)
    if not active or active['pack_id'] != pack_id or not (owner := active.get('promotion_run_id')):
        raise QueueChanged('No bound promotion owns this dispatch')
    snapshot = RunStore(root).read(owner)
    allowed = {'cancelled'} if cancelled_only else {'cancelled', 'failed'}
    if snapshot['definition']['id'] != 'evolis-release-promote' or terminal_state(snapshot) not in allowed:
        raise QueueChanged('Cancel the owning promotion Run before releasing this dispatch')
    ready_key = 'ready:' + active['head_sha']
    if any(event.get('kind') == 'delivery_write_intent' and event.get('tool_name') == 'evolis_land_promote'
           and event.get('write_key') != ready_key for event in snapshot['decisions']):
        raise QueueChanged('Landing may have started; read back the original promotion before recovery')
    # Cancellation is terminal; the dispatch transaction still compares owner, pack, phase and queue revision.
    return index.release_pending(target, pack_id, revision, owner=owner)


def reserve_dispatch(root: Path, fleet: Fleet, revision: int, pack_id: str) -> dict[str, Any]:
    if not _PACK_ID.fullmatch(pack_id):
        raise ValueError('Expected an exact train pack ID')
    index = DispatchIndex(Database.for_profile(root))
    target = fleet.storage.target
    if target != 'develop':
        raise ValueError('Stable promotion uses the existing single-car native workflow')
    active = index.current(target)
    if active:
        if (active['pack_id'], active['queue_revision']) != (pack_id, revision):
            raise QueueChanged('A different promotion dispatch is still reserved for this target')
        _check_replay(root, index, active)
        return _current_receipt(fleet, revision, active)
    manifest = index.pack(pack_id)
    if manifest is None or manifest['target'] != target:
        raise FileNotFoundError('No prepared pack for this train target')
    snapshot = fleet.read()
    accepted = tuple(source['run_id'] for source in manifest['sources'])
    if (snapshot.revision != revision or manifest['queue_revision'] != revision or snapshot.state.paused
            or not accepted or snapshot.plan.ready[:len(accepted)] != accepted):
        raise QueueChanged('Dispatch requires the exact current unpaused queue head and pack revision')
    stamp = _pack_checkout(root, manifest)
    edit = None if stamp is not None else admission.single(root, fleet, revision, accepted[0])
    check_dispatch_live(root, manifest, accepted)
    if edit is None:
        reserved = index.dispatch(target, revision, manifest, pack_checkout=stamp,
                                  unchanged=lambda: reservation.unchanged(root, manifest, stamp))
        verify_reservation(root, index, reserved)
    else:
        # The live probe may outlast local source or definition changes. The storage owner
        # compares the edit fence once more under the queue write lock.
        if admission.single(root, fleet, revision, accepted[0]) != edit:
            raise QueueChanged('train_board_changed')
        single.require(manifest, single.policy(root))
        reserved = index.dispatch_single(target, revision, manifest, board_edit=edit)
    return _current_receipt(fleet, revision, reserved)


def _check_replay(root, index, active):
    if 'pack_checkout' in active or (not active.get('promotion_run_id') and requires_native_pack(active)):
        verify_reservation(root, index, active)
    elif not active.get('promotion_run_id'):
        single.require(active, single.policy(root))


def _pack_checkout(root, manifest):
    if not requires_native_pack(manifest):
        single.require(manifest, single.policy(root))
        return None
    if 'single' in manifest:
        raise LandingBlocked('native_pack_required')
    try:
        return reservation.verify(root, manifest)
    except (KeyError, AttributeError, OSError, TypeError, RuntimeError, ValueError, StopIteration) as exc:
        raise LandingBlocked('native_pack_required') from exc


def verify_reservation(root, index, active):
    try:
        return reservation.check(root, index, active)
    except (KeyError, AttributeError, OSError, TypeError, RuntimeError, ValueError, StopIteration) as exc:
        raise LandingBlocked('native_pack_required') from exc


def _current_receipt(fleet: Fleet, revision: int, reserved: dict[str, Any]) -> dict[str, Any]:
    # A reservation survives a pause for explicit recovery, not as a fresh dispatch receipt.
    view = fleet.storage.snapshot(require_schema=True)
    snapshot = fleet.decode(view['queue'], view['inbox'])
    if (view['dispatch'] != reserved or reserved['phase'] != 'pending_promotion'
            or snapshot.revision != revision or snapshot.state.paused):
        raise QueueChanged('Train queue or dispatch changed; reload before continuing')
    return reserved


def check_dispatch_live(root: Path, manifest: dict[str, Any], accepted: tuple[str, ...]) -> None:
    target = manifest['target']
    fleet = Fleet(QueueStorage(Database.for_profile(root), target))
    snapshot = fleet.read()
    _check_manifest_sources(manifest, accepted, snapshot)
    try:
        repo = source_repository(root, accepted)
        vcs = GitHubTrainVcs(repo, root / 'evolis' / 'train' / 'packs' / 'worktrees', REPO)
        verify_candidate(vcs, repo, manifest)
        for source in manifest['sources']:
            _require_unlanded(root, repo, vcs, source, manifest['base_sha'])
        _check_reconciled_prerequisites(snapshot, accepted, repo, manifest['base_sha'])
        if vcs.resolve_ref(f'refs/heads/{target}', repo_key=PRIMARY_REPO_KEY) != manifest['base_sha']:
            raise LandingBlocked('Train target advanced during landing checks; prepare a fresh pack')
    except (OSError, ValueError, KeyError) as exc:
        raise LandingBlocked('Dispatch blocked: exact train or landing evidence is unavailable') from exc


def _check_manifest_sources(manifest: dict[str, Any], selected: tuple[str, ...], snapshot: QueueSnapshot) -> None:
    if (snapshot.revision != manifest['queue_revision'] or snapshot.state.paused
            or snapshot.plan.ready[:len(selected)] != selected):
        raise QueueChanged('Train queue changed before the live landing gate')
    nodes = {node.run_id: node for node in snapshot.state.nodes}
    for source in manifest['sources']:
        car = nodes[source['run_id']].pinned_car()
        if (car.branch, car.head, car.fixed_tag) != (source['branch'], source['head_sha'], source['tag']):
            raise LandingBlocked('Dispatch blocked: prepared source does not match the exact queued car')


def _check_reconciled_prerequisites(snapshot: QueueSnapshot, selected: tuple[str, ...], repo: Path, base: str) -> None:
    nodes = {node.run_id: node for node in snapshot.state.nodes}
    pending = list(selected)
    seen: set[str] = set()
    while pending:
        run_id = pending.pop()
        if run_id in seen:
            continue
        seen.add(run_id)
        node = nodes[run_id]
        if node.external_landing and not landing_in_history(repo, node.external_landing.landing_sha, base):
            raise LandingBlocked(f'Dispatch blocked: reconciled prerequisite {run_id} is absent from target history')
        pending.extend(node.after)


def live_train_base(root: Path, source_ids: tuple[str, ...]) -> str:
    repo = source_repository(root, source_ids)
    vcs = GitHubTrainVcs(repo, root / 'evolis' / 'train' / 'packs' / 'worktrees', REPO)
    return vcs.resolve_ref('refs/heads/develop', repo_key=PRIMARY_REPO_KEY)


def verify_candidate(vcs: GitHubTrainVcs, repo: Path, manifest: dict[str, Any]) -> None:
    if vcs.resolve_ref(f'refs/heads/{manifest["target"]}', repo_key=PRIMARY_REPO_KEY) != manifest['base_sha']:
        raise QueueChanged('Train target advanced; prepare and verify a fresh pack')
    if manifest['version'] in vcs.fixed_tags():
        raise QueueChanged('Train version is already published; prepare and verify a fresh pack')
    head = manifest['head_sha']
    tree = run_git(repo, 'rev-parse', '--verify', '--end-of-options', head + '^{tree}', local_only=True)
    if tree != manifest['tree_sha']:
        raise QueueChanged('The exact prepared train tree is unavailable')
    for source in manifest['sources']:
        branch = vcs.resolve_ref(f'refs/heads/{source["branch"]}', repo_key=PRIMARY_REPO_KEY)
        tag = vcs.resolve_ref(f'refs/tags/{source["tag"]}^{{commit}}', repo_key=PRIMARY_REPO_KEY)
        if branch != source['head_sha'] or tag != source['head_sha']:
            raise QueueChanged('A train source branch or fixed tag moved')
