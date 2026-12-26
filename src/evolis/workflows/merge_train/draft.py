"""Planning metadata stays separate from the executable release queue and its pinned Cars."""

from dataclasses import dataclass, replace

from pydantic import TypeAdapter

from evolis.contracts.train_picker import Associate, BindDraft, DraftIssue, Pick, SetPacking, Workspace
from evolis.storage.train_fleet import FleetRow
from evolis.storage.train_queue import QueueChanged

from .fleet import FleetState
from .queue import RunNode, plan_queue

__all__ = ['DraftState', 'Work', 'apply_edit', 'decode', 'encode', 'plan', 'work_for']


@dataclass(frozen=True)
class Work:
    node_id: str
    workflow: str
    issue: Pick
    workspace: Workspace | None
    bound: str | None = None

    @property
    def current(self) -> str:
        return self.bound or self.node_id


@dataclass(frozen=True)
class DraftState(FleetState):
    associations: tuple[Pick, ...] = ()
    work: tuple[Work, ...] = ()
    no_pack: bool = False


_STATE = TypeAdapter(DraftState)
_LEGACY = TypeAdapter(FleetState)


def decode(row: FleetRow) -> DraftState:
    return _STATE.validate_json(row.payload, strict=True)


def encode(row: FleetRow, state: DraftState) -> str:
    if row.legacy:
        return _LEGACY.dump_json(state).decode()
    return _STATE.dump_json(state).decode()


def plan(row: FleetRow, state: DraftState):
    nodes = state.nodes
    # The release queue's workflow_id is a dispatch invariant, not the requested preparation workflow.
    # A development step is never itself part of a multi-car promotion.
    heat = {w.current for w in state.work if w.workflow == 'evolis-development'}
    if state.no_pack or heat:
        nodes = tuple(replace(n, no_pack=True) if state.no_pack or n.run_id in heat else n for n in nodes)
    return plan_queue(nodes, target=row.target or 'develop', max_pack_size=state.max_pack_size)


def work_for(state: DraftState, key: str) -> Work:
    item = next((work for work in state.work if work.node_id == key), None)
    if not item or item.bound:
        raise QueueChanged('missing_or_bound_placeholder')
    return item


def _declare(state: DraftState, edit: DraftIssue, source: Pick) -> DraftState:
    if (not source.can_declare or source.key != edit.key or source.version != edit.version
            or source.kind not in ('multica_issue', 'github_issue')):
        raise QueueChanged('source_mismatch')
    if any(w.issue.key == source.key or w.node_id == edit.node_id for w in state.work):
        raise QueueChanged('duplicate_draft_source')
    work = Work(edit.node_id, edit.workflow, source, edit.query.workspace)
    node = RunNode(edit.node_id, None, after=tuple(edit.after), no_pack=edit.no_pack, placeholder=True)
    return replace(state, nodes=(*state.nodes, node), work=(*state.work, work))


def _bind(state: DraftState, edit: BindDraft, actual: RunNode) -> DraftState:
    work = work_for(state, edit.node_id)
    if (actual.run_id != edit.run_id or actual.status != 'completed' or actual.placeholder
            or any(w.node_id == actual.run_id for w in state.work)):
        raise QueueChanged('source_mismatch')
    nodes = []
    for current in state.nodes:
        node = current
        if node.run_id == work.node_id:
            if not node.placeholder or node.status != 'pending':
                raise QueueChanged('invalid_transition')
            node = replace(actual, after=node.after, priority=node.priority, no_pack=node.no_pack)
        after = tuple(actual.run_id if key == work.node_id else key for key in node.after)
        nodes.append(replace(node, after=after))
    records = tuple(replace(w, bound=actual.run_id) if w == work else w for w in state.work)
    return replace(state, nodes=tuple(nodes), work=records)


def _policy(state: DraftState, edit: SetPacking) -> DraftState:
    if edit.node_id is None:
        return replace(state, no_pack=edit.no_pack)
    key = next((w.current for w in state.work if w.node_id == edit.node_id), edit.node_id)
    if not any(n.run_id == key and n.status in ('pending', 'completed') for n in state.nodes):
        raise QueueChanged('invalid_transition')
    return replace(state, nodes=tuple(replace(n, no_pack=edit.no_pack) if n.run_id == key else n for n in state.nodes))


def apply_edit(row: FleetRow, state: DraftState, edit, resolved: Pick | RunNode | None) -> DraftState:
    if not state.paused or row.target == 'main':
        raise QueueChanged('paused_develop_draft_required')
    if isinstance(edit, Associate) and isinstance(resolved, Pick):
        if (resolved.kind not in ('github_pr', 'git_tag') or resolved.kind != edit.query.kind
                or resolved.key != edit.key or resolved.version != edit.version
                or any(item.key == edit.key for item in state.associations)):
            raise QueueChanged('source_mismatch')
        return replace(state, associations=(*state.associations, resolved))
    if isinstance(edit, SetPacking):
        return _policy(state, edit)
    if isinstance(edit, DraftIssue) and isinstance(resolved, Pick):
        return _declare(state, edit, resolved)
    if isinstance(edit, BindDraft) and isinstance(resolved, RunNode):
        return _bind(state, edit, resolved)
    raise QueueChanged('source_mismatch')
