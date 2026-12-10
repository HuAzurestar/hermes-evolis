"""Bind a queue car to the exact committed delivery and its remote fixed tag."""

from pathlib import Path
from typing import Any

from ...connectors.git.merge_train import changed_ranges  # noqa: TID252 - relocatable Hermes payload
from ...connectors.git.workspace import (  # noqa: TID252 - relocatable Hermes payload
    EVOLIS_REPO,
    github_origin,
    require_github_origin,
)
from ...core.run_store import RunStore  # noqa: TID252 - relocatable Hermes payload
from ...core.session_binding import terminal_state  # noqa: TID252 - relocatable Hermes payload
from ..release_promote import release_promotion  # noqa: TID252 - relocatable Hermes payload
from .planning import Car, LineRange
from .projections import SourceState
from .queue import RunNode
from .topology import Topology

__all__ = ['bind_delivery', 'read_source_state', 'register_source', 'source_repository']


def read_source_state(store: RunStore, run_id: str) -> SourceState:
    try:
        snapshot = store.read(run_id)
    except FileNotFoundError:
        return 'missing_run'
    state = terminal_state(snapshot)
    if state == 'failed':
        return 'failed'
    if state == 'cancelled':
        return 'cancelled'
    return 'awaiting_pin' if state == 'completed' else 'running'


def _preview(snapshot: dict[str, Any]) -> tuple[str, str]:
    decisions = snapshot['decisions']
    checkout = next((d for d in reversed(decisions) if d.get('kind') == 'checkout' and
                     d.get('task_name') == 'land-promote' and d.get('action') == 'success' and
                     d.get('to') == 'S'), {})
    call_id = checkout.get('metadata', {}).get('call_id')
    result = next((d.get('result', {}) for d in decisions if call_id and d.get('call_id') == call_id and
                   d.get('kind') == 'task_tool_finished' and d.get('task_name') == 'land-promote' and
                   d.get('tool_name') == release_promotion.LAND and d.get('status') == 'ok' and
                   d.get('claim_id') == checkout.get('claim_id')), {})
    if (snapshot['definition']['id'] != release_promotion.WORKFLOW or result.get('ready') is not True or
            result.get('base_branch') != 'develop' or result.get('repository') != EVOLIS_REPO):
        raise ValueError('Stable train source needs a completed develop promotion Run')
    return result['merge_sha'], result['fixed_tag']


def _repo(snapshot: dict[str, Any]) -> Path:
    repo = Path(snapshot['workspace']['repo_dir']).resolve(strict=True)
    origin, slug = github_origin(repo)
    if slug != EVOLIS_REPO:
        raise ValueError('Train source is not from the registered Evolis repository')
    require_github_origin(repo, origin)
    return repo


def source_repository(root: Path, run_ids: tuple[str, ...]) -> Path:
    store = RunStore(root)
    repos = {_repo(store.read(run_id)) for run_id in run_ids}
    if len(repos) != 1:
        raise ValueError('Train batch must use one exact source checkout')
    return repos.pop()


def register_source(root: Path, target: str, run_id: str, *, priority: int = 0, no_pack: bool = False) -> RunNode:
    snapshot = RunStore(root).read(run_id)
    states = snapshot.get('task_states')
    if target == 'develop' and states and set(states.values()) != {'S'}:
        if (snapshot['definition']['id'] != 'evolis-development'
                or snapshot.get('execution_scope', {}).get('review_only') is True):
            raise ValueError('Pending train source must be an Evolis heat-test delivery Run')
        _repo(snapshot)
        return RunNode(run_id, None, priority=priority, no_pack=no_pack)
    return bind_delivery(root, target, run_id, priority=priority, no_pack=no_pack)


def bind_delivery(root: Path, target: str, run_id: str, *, priority: int = 0, no_pack: bool = False) -> RunNode:
    store = RunStore(root)
    snapshot = store.read(run_id)
    states = snapshot.get('task_states')
    if not states or set(states.values()) != {'S'}:
        raise ValueError('Train source needs a completed release Run')
    repo = _repo(snapshot)
    if target == 'develop':
        branch, pinned = release_promotion.from_run(store, EVOLIS_REPO, run_id)
        head, tag = release_promotion.pin_heat(repo, branch)
        if head != pinned:
            raise ValueError('Heat branch moved after the Run landed')
        changes = tuple(LineRange(*span) for span in changed_ranges(repo, head))
    elif target == 'main':
        branch, changes = 'develop', ()
        head, tag = release_promotion.pin_preview(repo, branch)
        if head is None or (head, tag) != _preview(snapshot):
            raise ValueError('Develop tip does not match the Run fixed-tag receipt')
    else:
        raise ValueError('Unknown train target')
    car = Car(branch, head, changes, fixed_tag=tag)
    Topology.validate(target, (car,))
    return RunNode(run_id, car, status='completed', priority=priority, no_pack=no_pack)
