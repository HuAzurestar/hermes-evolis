"""Read back the fixed tag, smoke its exact installed tree and close the train slot."""

import re
from pathlib import Path
from typing import Any

from ...connectors.git.workspace import WorkspaceError, run_git  # noqa: TID252 - relocatable Hermes payload
from ...connectors.github.merge_train import GitHubTrainVcs  # noqa: TID252 - relocatable Hermes payload
from ...ports import PRIMARY_REPO_KEY, NodeContext, NodeDefinition  # noqa: TID252 - relocatable Hermes payload
from ...storage.database import Database  # noqa: TID252 - relocatable Hermes payload
from ...storage.train_dispatch import DispatchIndex  # noqa: TID252 - relocatable Hermes payload
from ...storage.train_queue import QueueChanged, QueueStorage  # noqa: TID252 - relocatable Hermes payload
from ..merge_train import recovery  # noqa: TID252 - relocatable Hermes payload
from ..merge_train.fleet import Fleet  # noqa: TID252 - relocatable Hermes payload
from ..merge_train.local_pack_gate import LocalPackGate  # noqa: TID252 - relocatable Hermes payload
from .release_policy import REPO

__all__ = ['complete_train_landing']

_REPORT = re.compile(r'probe-[a-f0-9]{32}/report\.json')


def _recovery_offer(root: Path, cwd: Path, facts: dict[str, Any]) -> dict[str, Any]:
    """Generate a local candidate only. This result grants no remote write authority."""
    execution = root / 'evolis' / 'train' / 'packs'
    failed = recovery.FailedLanding(facts['train']['pack_id'], facts['merge_sha'], facts['fixed_tag'])
    try:
        vcs = GitHubTrainVcs(cwd, execution / 'worktrees', REPO)
        proposal = recovery.prepare_recovery(vcs, failed, vcs.fixed_tags())
    except (OSError, ValueError):
        return {'state': 'local_revert_unavailable'}
    return {'state': 'local_revert_prepared', 'proposal': {
        'branch': proposal.branch, 'base_sha': proposal.candidate.base,
        'head_sha': proposal.candidate.head, 'version': proposal.version,
    }}


def _output(facts: dict[str, Any], saved: dict[str, Any]) -> dict[str, Any]:
    smoke = saved['smoke']
    if any(smoke[key] != facts[key] for key in ('merge_sha', 'fixed_tag', 'tree_sha')):
        raise WorkspaceError('Committed train smoke does not match the current landing')
    passed = smoke['status'] == 'passed'
    return {**facts, 'ready': passed, 'state': 'landing_verified' if passed else 'train_post_smoke_failed',
            'train_smoke': smoke, 'train_queue_revision': saved['queue_revision']}


def _smoke(root: Path, cwd: Path, facts: dict[str, Any]) -> dict[str, Any] | None:
    pack_id = facts['train']['pack_id']
    execution = root / 'evolis' / 'train' / 'packs'
    vcs = GitHubTrainVcs(cwd, execution / 'worktrees', REPO)
    tag, merged = facts['fixed_tag'], facts['merge_sha']
    tag_ref = f'refs/tags/{tag}^{{commit}}'
    if vcs.resolve_ref(tag_ref, repo_key=PRIMARY_REPO_KEY) != merged:
        raise WorkspaceError('Fixed tag moved before the train smoke')
    evidence = execution / pack_id
    evidence.mkdir(mode=0o700, parents=True, exist_ok=True)
    inputs = {'repo_key': PRIMARY_REPO_KEY, 'target': facts['base_branch'], 'base_sha': facts['base_sha'],
              'head_sha': merged, 'fixed_tag': tag, 'tree_sha': facts['tree_sha']}
    node = NodeDefinition('merge_train.post_merge', 'gate')
    gate = LocalPackGate(vcs, evidence)
    checked = gate.execute(node, NodeContext(pack_id, f'{pack_id}:post_merge:{merged}', inputs))
    if checked.state == 'pending':
        return None
    report = checked.output.get('report')
    if any(checked.output.get(key) != val for key, val in inputs.items()) or not (
        isinstance(report, str) and _REPORT.fullmatch(report) and (evidence / report).is_file()
    ):
        raise WorkspaceError('No exact installed smoke receipt for the landed train')
    if vcs.resolve_ref(tag_ref, repo_key=PRIMARY_REPO_KEY) != merged or run_git(
        cwd, 'rev-parse', merged + '^{tree}', local_only=True,
    ) != facts['tree_sha']:
        raise WorkspaceError('Train release identity changed during its installation smoke')
    return {'stats_ref': report, 'merge_sha': merged, 'fixed_tag': tag, 'tree_sha': facts['tree_sha'],
            'status': 'passed' if checked.state == 'succeeded' else 'failed'}


def complete_train_landing(root: Path, snapshot: dict, cwd: Path, facts: dict[str, Any]) -> dict[str, Any]:
    train = facts.get('train')
    if train is None:
        return facts
    database = Database.for_profile(root)
    index = DispatchIndex(database)
    pack_id, target = train['pack_id'], facts['base_branch']
    if saved := index.outcome(pack_id):
        if saved.get('promotion_run_id') != snapshot['run_id']:
            raise WorkspaceError('The posted train receipt belongs to another promotion')
        return _output(facts, saved)
    active = index.current(target)
    if active is None or active['pack_id'] != pack_id or active.get('promotion_run_id') != snapshot['run_id']:
        raise WorkspaceError('No current train reservation for this landing')
    smoke = _smoke(root, cwd, facts)
    if smoke is None:
        return {**facts, 'ready': False, 'state': 'train_post_smoke_unavailable'}
    if smoke['status'] == 'failed':
        smoke['recovery'] = _recovery_offer(root, cwd, facts)
    try:
        saved = Fleet(QueueStorage(database, target)).finish_dispatch(active, smoke)
    except QueueChanged as exc:
        raise WorkspaceError(str(exc)) from exc
    return _output(facts, saved)
