"""Reviewable one-car reconciliation, with no provider writes."""

import json
import re
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from typing import Any

from ...connectors.git.merge_train import (  # noqa: TID252 - relocatable Hermes payload
    LandingHistory,
    TestedLanding,
    landing_history,
    verify_landing_tree,
)
from ...connectors.github.merge_train import GitHubTrainVcs  # noqa: TID252 - relocatable Hermes payload
from ...core.run_store import RunStore  # noqa: TID252 - relocatable Hermes payload
from ...ports import PRIMARY_REPO_KEY  # noqa: TID252 - relocatable Hermes payload
from ..release_promote import release_promotion  # noqa: TID252 - relocatable Hermes payload
from ..release_promote.release_policy import REPO  # noqa: TID252 - relocatable Hermes payload
from .fleet import Fleet, QueueChanged, QueueSnapshot
from .queue import ExternalLanding, RunNode
from .sources import source_repository

__all__ = ['check_source_landing', 'reconcile_car']


def _run_pin(root: Path, run_id: str) -> tuple[str, str]:
    return release_promotion.from_run(RunStore(root), REPO, run_id)


def check_source_landing(root: Path, repo: Path, vcs: GitHubTrainVcs, source: dict[str, Any],
                         base: str) -> tuple[LandingHistory, str]:
    run_id, branch, head, tag = (source[key] for key in ('run_id', 'branch', 'head_sha', 'tag'))
    try:
        if (_run_pin(root, run_id) != (branch, head)
                or vcs.resolve_ref(f'refs/heads/{branch}', repo_key=PRIMARY_REPO_KEY) != head
                or vcs.resolve_ref(f'refs/tags/{tag}^{{commit}}', repo_key=PRIMARY_REPO_KEY) != head):
            return LandingHistory('delivery_identity_changed'), ''
        proof = landing_history(repo, head, base)
        if proof.landing_sha or proof.method == 'disjoint_delivery_history':
            return proof, ''
        bound = _native_landing(root, repo, vcs, source, base)
        return bound or (proof, '')
    except (OSError, ValueError, KeyError, StopIteration):
        return LandingHistory('delivery_evidence_unavailable'), ''


def _native_landing(root: Path, repo: Path, vcs: GitHubTrainVcs, source: dict[str, Any],
                    base: str) -> tuple[LandingHistory, str] | None:
    identity = {'repository': REPO, 'base_branch': 'develop', 'source_sha': source['head_sha'],
                'source_tag': source['tag'], 'source_branch': source['branch'], 'state': 'landing_verified',
                'ready': True}
    store = RunStore(root)
    matches = []
    for row in store.list_runs():
        if row['definition']['id'] != release_promotion.WORKFLOW or row['task_states'].get('land-promote') != 'S':
            continue
        result = _land_receipt(row)
        if (not result or 'train' in result or any(result.get(key) != value for key, value in identity.items())):
            continue
        merge = result['merge_sha']
        tested = TestedLanding(merge, result['base_sha'], result['tree_sha'], result['head_sha'])
        fixed = f'refs/tags/{result["fixed_tag"]}^{{commit}}'
        if verify_landing_tree(repo, base, tested) and vcs.resolve_ref(fixed, repo_key=PRIMARY_REPO_KEY) == merge:
            matches.append((LandingHistory('native_promotion_receipt', merge), row['run_id']))
    return matches[0] if len(matches) == 1 else None


def _land_receipt(snapshot: dict) -> dict | None:
    events = snapshot['decisions']
    checkout = next((e for e in reversed(events) if e.get('kind') == 'checkout'
                     and e.get('task_name') == 'land-promote' and e.get('action') == 'success'
                     and e.get('to') == 'S'), None)
    if not checkout or not (call_id := checkout.get('metadata', {}).get('call_id')):
        return None
    results = [e.get('result') for e in events if e.get('kind') == 'task_tool_finished'
               and e.get('tool_name') == release_promotion.LAND and e.get('task_name') == 'land-promote'
               and e.get('status') == 'ok' and e.get('call_id') == call_id
               and e.get('claim_id') == checkout.get('claim_id') and e.get('binding_id') == checkout.get('binding_id')
               and not (e.get('late_after_stop') or e.get('late_after_takeover'))]
    return results[0] if len(results) == 1 else None


def reconcile_car(root: Path, fleet: Fleet, run_id: str, revision: int, plan_id: str | None = None) -> dict:
    if (fleet.storage.target != 'develop' or not re.fullmatch('[a-f0-9]{32}', run_id)
            or (plan_id is not None and not re.fullmatch('[a-f0-9]{64}', plan_id))):
        raise ValueError('Reconciliation requires develop, an exact Run ID and, for apply, an exact plan ID')
    snapshot = fleet.read()
    node = next((node for node in snapshot.state.nodes if node.run_id == run_id), None)
    if node is None:
        raise ValueError('Unknown train Run ID')
    car = node.pinned_car()
    identity = {'repository': REPO, 'target': 'develop', 'run_id': run_id, 'branch': car.branch,
                'source_sha': car.head, 'fixed_tag': car.fixed_tag}
    if existing := node.external_landing:
        if plan_id is None or (plan_id, revision) == (existing.plan_id, existing.reviewed_revision):
            return _applied(identity, existing)
        raise QueueChanged('This car was already reconciled by a different plan')
    if revision != snapshot.revision:
        raise QueueChanged('Train queue changed; request a fresh reconciliation plan')
    if node.status != 'completed':
        raise QueueChanged('Only completed, unlanded queue cars can be reconciled')
    result = _plan(root, snapshot, node, identity)
    if 'reason' in result:
        return _blocked(result, result['reason'], plan_id)
    if plan_id is None:
        return {**result, 'status': 'reviewable'}
    if plan_id != result['plan_id']:
        raise QueueChanged('Reconciliation proof or target changed; review a fresh plan')
    receipt = ExternalLanding(result['base_sha'], result['landing_sha'], result['method'], plan_id, revision,
                              result['promotion_run_id'])
    _commit_plan(fleet, run_id, receipt)
    return _applied(identity, receipt)


def _commit_plan(fleet: Fleet, run_id: str, receipt: ExternalLanding) -> None:
    try:
        fleet.reconcile_landed(run_id, receipt)
    except QueueChanged:
        # The winning call may have committed before its response was lost.
        if not any(entry.run_id == run_id and entry.external_landing == receipt for entry in fleet.read().state.nodes):
            raise


def _plan(root: Path, snapshot: QueueSnapshot, node: RunNode, identity: dict) -> dict:
    run_id = node.run_id
    car = node.pinned_car()
    result = {**identity, 'revision': snapshot.revision}
    try:
        repo = source_repository(root, (run_id,))
        vcs = GitHubTrainVcs(repo, root / 'evolis' / 'train' / 'packs' / 'worktrees', REPO)
        base = vcs.resolve_ref('refs/heads/develop', repo_key=PRIMARY_REPO_KEY)
    except (OSError, ValueError, KeyError):
        return {**result, 'reason': 'target_or_source_unavailable'}
    result['base_sha'] = base
    source = {'run_id': run_id, 'branch': car.branch, 'head_sha': car.head, 'tag': car.fixed_tag}
    proof, promotion_run = check_source_landing(root, repo, vcs, source, base)
    if proof.landing_sha is None:
        return {**result, 'reason': proof.method}
    nodes = {entry.run_id: entry for entry in snapshot.state.nodes}
    if any(nodes[parent].status != 'landed' for parent in node.after):
        return {**result, 'reason': 'unlanded_prerequisites'}
    result.update(landing_sha=proof.landing_sha, method=proof.method, promotion_run_id=promotion_run)
    digest = sha256(json.dumps([str(root.resolve()), result], sort_keys=True).encode()).hexdigest()

    try:
        live = vcs.resolve_ref('refs/heads/develop', repo_key=PRIMARY_REPO_KEY)
    except (OSError, ValueError):
        return {**result, 'reason': 'target_unavailable'}
    if live != base:
        return {**result, 'reason': 'target_moved'}
    return {**result, 'plan_id': digest}


def _blocked(result: dict, reason: str, plan_id: str | None) -> dict:
    if plan_id is not None:
        raise QueueChanged(f'Reconciliation was not applied: {reason}')
    return {**result, 'status': 'blocked', 'reason': reason}


def _applied(identity: dict, receipt: ExternalLanding) -> dict:
    return {**identity, **asdict(receipt), 'status': 'reconciled', 'revision': receipt.reviewed_revision + 1}
