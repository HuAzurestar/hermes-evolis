"""Local-only assembly of an accepted intake. No publish, dispatch, or CI authority."""

from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from typing import Any

from ..connectors.git import merge_train as git  # noqa: TID252 - relocatable Hermes payload
from ..connectors.git.workspace import (  # noqa: TID252 - relocatable Hermes payload
    EVOLIS_REPO,
    WorkspaceError,
    worktree_identity,
)
from ..connectors.github.merge_train import GitHubTrainVcs  # noqa: TID252 - relocatable Hermes payload
from ..ports import PRIMARY_REPO_KEY  # noqa: TID252 - relocatable Hermes payload
from ..storage.database import Database  # noqa: TID252 - relocatable Hermes payload
from ..storage.train_queue import QueueStorage  # noqa: TID252 - relocatable Hermes payload
from ..workflows.merge_train import sources  # noqa: TID252 - relocatable Hermes payload
from ..workflows.release_promote import release_promotion  # noqa: TID252 - relocatable Hermes payload
from . import actions, gate, handoff, intake, pack_await
from .graph import digest

__all__ = ['TASK', 'TOOL', 'accepted_assembly', 'diagnosis', 'execute', 'gate', 'intake', 'methods',
           'accepted_handoff', 'baseline', 'probe_inputs', 'subset_tree',
           'green_inputs', 'handoff', 'retirable_tree', 'success_gate']

TASK = 'pack-assemble'
TOOL = 'train_pack_assemble'


def methods() -> dict[str, str]:
    return {'evolis.train_pack_intake': intake.TOOL, 'evolis.train_pack_assemble': TOOL,
            'evolis.train_pack_gate_read': gate.TOOL, 'evolis.train_pack_diagnose': gate.DIAGNOSE,
            'evolis.train_pack_readback': handoff.READ}


def _receipt(snapshot, task, tool, claim, call):
    matches = [d for d in snapshot['decisions'] if d['kind'] == 'task_tool_finished' and d.get('call_id') == call]
    if not call or len(matches) != 1:
        raise WorkspaceError('missing_pack_receipt')
    row = matches[0]
    if (row.get('task_name') != task or row.get('tool_name') != tool or row.get('claim_id') != claim
            or row.get('binding_id') != snapshot['control']['binding']['binding_id'] or row.get('status') != 'ok'
            or row.get('late_after_stop') or row.get('late_after_takeover') or row['result'].get('ready') is not True):
        raise WorkspaceError('invalid_pack_receipt')
    return row['result']


def _accepted(snapshot, call):
    prior = next((d for d in reversed(snapshot['decisions']) if d['kind'] == 'checkout'
                  and d['task_name'] == intake.TASK), {})
    control = snapshot['control']
    binding = control['binding']['binding_id']
    if (snapshot['definition']['id'] != intake.WORKFLOW or snapshot.get('workspace')
            or (snapshot.get('execution_scope') or {}).get('review_only')
            or snapshot['task_states'].get(intake.TASK) != 'S' or prior.get('action') != 'success'
            or prior.get('to') != 'S' or prior.get('binding_id') != binding or not prior.get('claim_id')
            or prior['metadata'].get('call_id') != call):
        raise WorkspaceError('missing_accepted_intake')
    selection = _receipt(snapshot, intake.TASK, intake.TOOL, prior['claim_id'], call)['selection']
    if (selection['claim_id'] != prior['claim_id'] or selection['pack_run_id'] != snapshot['run_id']
            or selection['definition_digest'] != digest(snapshot['definition']) or selection['binding_id'] != binding
            or selection.get('stop_revision') != control.get('stop_revision')
            or selection['repository'] != EVOLIS_REPO):
        raise WorkspaceError('stale_intake_owner')
    return selection


def _workspace(root, selected):
    repo = sources.source_repository(root, tuple(selected['ordered_source_run_ids']))
    folder = root.resolve(strict=True) / 'evolis' / 'train' / 'assembly'
    path = folder / selected['pack_run_id']
    if path.parent != folder or path.resolve() != path:
        raise WorkspaceError('unsafe_assembly_path')
    return repo, path, GitHubTrainVcs(repo, folder, EVOLIS_REPO)


def _identity(repo, path):
    common, private = worktree_identity(path)
    if (path.resolve(strict=True) != path or common != worktree_identity(repo)[0] or common == private
            or (private / 'gitdir').read_text(encoding='utf-8').rstrip('\n') != str(path / '.git')):
        raise WorkspaceError('assembly_tree_changed')
    return digest([(str(p), p.stat().st_dev, p.stat().st_ino) for p in (path, common, private)])


def _version(repo, vcs, selected):
    base = git.package_version(repo, selected['base_sha'])
    return release_promotion.select_version(base, 'develop', vcs.fixed_tags())


def _merges(path, selected, head, cursor, cars):
    merges = []
    for car in reversed(cars):
        tip, _, parents = git.inspect_commit(path, cursor)
        if tip != head or parents[1:] != (car['head_sha'],):
            raise WorkspaceError('invalid_assembly_parents')
        merges.append(dict(source_run_id=car['source_run_id'], commit=cursor, parents=list(parents)))
        cursor = parents[0]
    if cursor != selected['base_sha']:
        raise WorkspaceError('invalid_assembly_base')
    return merges[::-1]


def _proof(path, selected, head, version):
    tip, tree, parents = git.inspect_commit(path, head)
    if tip != head or git.package_version(path, tip) != version or len(parents) != 1:
        raise WorkspaceError('invalid_version_commit')
    merges = _merges(path, selected, head, parents[0], selected['cars'])
    changes = [f"- {c['source_run_id']}: `{c['fixed_tag']}` ({c['head_sha']})" for c in selected['cars']]
    return dict(status='assembled', head_sha=head, tree_sha=tree, version=version, merges=merges,
                changelog_digest=sha256('\n'.join(changes).encode()).hexdigest())


def _conflict(path, selected, cursor, conflict):
    tip, tree, _ = git.inspect_commit(path, cursor)
    ids = selected['ordered_source_run_ids']
    index = ids.index(conflict['source_run_id'])
    car = selected['cars'][index]
    if (tip != cursor or conflict['source_sha'] != car['head_sha'] or conflict['path_count'] < 1
            or set(conflict) != {'source_run_id', 'source_sha', 'path_count', 'paths_digest'}):
        raise WorkspaceError('invalid_conflict_checkpoint')
    merges = _merges(path, selected, cursor, cursor, selected['cars'][:index])
    return dict(status='conflict_for_triage', cursor_sha=cursor, cursor_tree=tree, merges=merges,
                conflict=conflict, conflict_digest=digest(conflict))


def _aborted(workspace, selected, car, step, identity):
    repo, path, _ = workspace
    if (step.conflicts != (car['head_sha'],) or len(step.conflict_files) != 1
            or step.conflict_files[0][0] != car['head_sha'] or _identity(repo, path) != identity):
        raise WorkspaceError('unverified_assembly_conflict')
    paths = step.conflict_files[0][1]
    conflict = dict(source_run_id=car['source_run_id'], source_sha=car['head_sha'],
                    path_count=len(paths), paths_digest=digest(paths))
    return {**_conflict(path, selected, step.head_sha, conflict), 'workspace_digest': identity}


def _assemble(workspace, selected, version, authorize):
    vcs_repo, path, vcs = workspace
    base = selected['base_sha']
    authorize()
    try:
        tree = vcs.create_worktree(selected['pack_run_id'], base, repo_key=PRIMARY_REPO_KEY)
    except FileExistsError as exc:
        raise WorkspaceError('assembly_reconciliation_required') from exc
    if tree.path != path or tree.base_sha != base:
        raise WorkspaceError('unexpected_assembly_tree')
    identity = _identity(vcs_repo, path)
    cursor = base
    for car in selected['cars']:
        authorize()
        if _identity(vcs_repo, path) != identity:
            raise WorkspaceError('assembly_tree_changed')
        step = git.assemble(path, cursor, (car['head_sha'],), keep_packaging_version=True)
        if step.conflicts:
            return _aborted(workspace, selected, car, step, identity)
        if step.head_sha == cursor:
            raise WorkspaceError('empty_assembly_step')
        cursor = step.head_sha
    authorize()
    if _identity(vcs_repo, path) != identity:
        raise WorkspaceError('assembly_tree_changed')
    head = git.finalize_version(path, version)
    if head == cursor:
        raise WorkspaceError('missing_version_commit')
    return {**_proof(path, selected, head, version), 'workspace_digest': identity}


def retirable_tree(root, selected, saved, started):
    """Local readback only. Never fetch, remove or adopt an assembly tree on cancellation."""
    repo, path, _ = _workspace(root, selected)
    if saved is None:
        return not started and not path.is_symlink() and not path.exists()
    record = saved['assembly']
    if (record.get('dispatchable') is not False or record['selection_digest'] != digest(selected)
            or record['workspace_digest'] != _identity(repo, path)
            or any(record[k] != selected[k] for k in ('operation_id', 'pack_run_id', 'base_sha'))):
        return False
    if record['status'] == 'conflict_for_triage':
        proof = _conflict(path, selected, record['cursor_sha'], record['conflict'])
    elif record['status'] == 'assembled':
        proof = _proof(path, selected, record['head_sha'], record['version'])
    else:
        return False
    return (all(record[k] == v for k, v in proof.items())
            and _identity(repo, path) == record['workspace_digest'])


def _context(snapshot, call, selected, claim=None):
    return dict(pack_run_id=snapshot['run_id'], intake_call_id=call, selection_digest=digest(selected),
                operation_id=selected['operation_id'], base_sha=selected['base_sha'],
                assembly_claim_id=claim or snapshot['control']['claims'][TASK]['claim_id'], dispatchable=False)


def _validate(root, selected, context, saved):
    repo, path, vcs = _workspace(root, selected)
    if saved['workspace_digest'] != _identity(repo, path):
        raise WorkspaceError('assembly_tree_changed')
    if saved['status'] == 'conflict_for_triage':
        proof = _conflict(path, selected, saved['cursor_sha'], saved['conflict'])
    else:
        proof = _proof(path, selected, saved['head_sha'], _version(repo, vcs, selected))
    if saved != {**context, **proof, 'workspace_digest': saved['workspace_digest']}:
        raise WorkspaceError('assembly_checkpoint_changed')
    intake.revalidate(root, selected)
    return repo


def execute(root: Path, snapshot: dict[str, Any], _cwd: Path | None, tool: str,
            args: dict[str, Any], authorize: Callable[[], None]) -> dict[str, Any]:
    if tool != TOOL or _cwd is not None or args.keys() != {'intake_call_id'}:
        raise WorkspaceError('invalid_assembly_request')
    call = args['intake_call_id']
    selected = _accepted(snapshot, call)
    context = _context(snapshot, call, selected)
    storage = QueueStorage(Database.for_profile(root), 'develop')
    if previous := storage.read(identity='train-assembly:' + snapshot['run_id']):
        receipt = previous['assembly']
        _validate(root, selected, context, receipt)
        authorize()
    else:
        intake.revalidate(root, selected)
        repo, path, vcs = _workspace(root, selected)
        proof = _assemble((repo, path, vcs), selected, _version(repo, vcs, selected), authorize)
        receipt = {**context, **proof}
        _validate(root, selected, context, receipt)
        authorize()
        storage.checkpoint(selected, receipt)
    return {'ready': True, 'assembly': receipt}


def accepted_assembly(root, snapshot, call):
    """Recover the exact accepted assembly, not another invocation of the same Git checkpoint."""
    prior = next((d for d in reversed(snapshot['decisions']) if d['kind'] == 'checkout'
                  and d['task_name'] == TASK), {})
    if (snapshot['task_states'].get(TASK) != 'S' or prior.get('action') != 'success'
            or prior.get('to') != 'S' or prior.get('binding_id') != snapshot['control']['binding']['binding_id']
            or not prior.get('claim_id') or prior['metadata'].get('call_id') != call):
        raise WorkspaceError('missing_accepted_assembly')
    claim = prior['claim_id']
    record = _receipt(snapshot, TASK, TOOL, claim, call)['assembly']
    selected = _accepted(snapshot, record['intake_call_id'])
    storage = QueueStorage(Database.for_profile(root), 'develop')
    saved = storage.read(identity='train-assembly:' + snapshot['run_id'])
    if not saved or saved['assembly'] != record or storage.read(identity='train-pack:' + snapshot['run_id']):
        raise WorkspaceError('assembly_checkpoint_changed')
    repo = _validate(root, selected, _context(snapshot, record['intake_call_id'], selected, claim), record)
    return record, repo


def _checkout(snapshot, task, call):
    accepted = next((d for d in reversed(snapshot['decisions']) if d['kind'] == 'checkout'
                     and d['task_name'] == task), {})
    if (snapshot['task_states'].get(task) != 'S' or accepted.get('action') != 'success'
            or accepted.get('to') != 'S' or accepted.get('binding_id') != snapshot['control']['binding']['binding_id']
            or not accepted.get('claim_id') or accepted['metadata'].get('call_id') != call):
        raise WorkspaceError('missing_accepted_gate' if task == gate.TASK else 'missing_accepted_triage')
    return accepted


def accepted_handoff(snapshot):
    rows = [d for d in snapshot['decisions'] if d['kind'] == 'checkout' and d['task_name'] == handoff.TASK
            and d.get('action') == 'success' and d.get('to') == 'S']
    if len(rows) != 1 or rows[0].get('missing') != []:
        raise WorkspaceError('missing_accepted_handoff')
    call = rows[0]['metadata']['call_id']
    accepted = _checkout(snapshot, handoff.TASK, call)
    result = _receipt(snapshot, handoff.TASK, handoff.READ, accepted['claim_id'], call)
    return accepted, result['handoff']


def green_inputs(root, snapshot, call):
    triage = _checkout(snapshot, gate.TRIAGE, call)
    claim = triage['claim_id']
    report = _receipt(snapshot, gate.TRIAGE, gate.DIAGNOSE, claim, call)['diagnosis']
    prior = _checkout(snapshot, gate.TASK, report['gate_call_id'])
    proof = _receipt(snapshot, gate.TASK, gate.TOOL, prior['claim_id'], report['gate_call_id'])['gate']
    if proof['status'] != 'passed' or proof['gate_claim_id'] != prior['claim_id']:
        raise WorkspaceError('unresolved_triage')
    record, repo = accepted_assembly(root, snapshot, proof['assembly_call_id'])
    selection = _accepted(snapshot, record['intake_call_id'])
    if selection.get('tail'):
        raise WorkspaceError('front_still_reserved')
    plan = actions.plan(repo, snapshot, record, proof['assembly_call_id'], prior['claim_id'])
    live = pack_await.proof(root, snapshot, plan)
    expected = gate.disposition(prior, live, selection['ordered_source_run_ids'], claim)
    if live['status'] != 'passed' or digest(live) != digest(proof) or digest(report) != digest(expected):
        raise WorkspaceError('stale_handoff_evidence')
    return selection, record, live, report


def baseline(root, snapshot, call):
    return probe_inputs(root, snapshot, call)[0]


def probe_inputs(root, snapshot, call):
    """Derive only the empty probe from the current accepted red gate and local Git objects."""
    accepted = _checkout(snapshot, gate.TASK, call)
    proof = _receipt(snapshot, gate.TASK, gate.TOOL, accepted['claim_id'], call)['gate']
    if proof['status'] != 'red_for_triage':
        raise WorkspaceError('baseline_requires_red_gate')
    report = diagnosis(root, snapshot, call)
    comparison = report['comparison_plan']
    if comparison['blocked_by'] or comparison['probes'][0]['ordered_source_run_ids']:
        raise WorkspaceError('baseline_unavailable')
    record, repo = accepted_assembly(root, snapshot, proof['assembly_call_id'])
    selected = _accepted(snapshot, record['intake_call_id'])
    _, path, _ = _workspace(root, selected)
    tip, tree, _ = git.inspect_commit(path, proof['base_sha'])
    original = actions.plan(repo, snapshot, record, proof['assembly_call_id'], accepted['claim_id'])
    if original['trigger_id'] != proof['trigger_id'] or tip != original['head_sha']:
        raise WorkspaceError('stale_baseline_inputs')
    plan = gate.baseline_plan(original, proof, comparison, tree)
    return plan, comparison, selected, record['version']


def diagnosis(root, snapshot, call) -> dict:
    accepted = _checkout(snapshot, gate.TASK, call)
    proof = _receipt(snapshot, gate.TASK, gate.TOOL, accepted['claim_id'], call)['gate']
    prior = next(r for r in reversed(snapshot['decisions'])
                 if r['kind'] == 'checkout' and r['task_name'] == intake.TASK)
    selected = _accepted(snapshot, prior['metadata']['call_id'])
    return gate.diagnose(root, snapshot, accepted, proof, selected['ordered_source_run_ids'])


def success_gate(root: Path, snapshot: dict[str, Any], task: str, claim: str,
                 metadata: dict[str, Any]) -> list[str]:
    if task == intake.TASK:
        return intake.success_gate(root, snapshot, task, claim, metadata)
    if task not in (TASK, gate.TASK, gate.TRIAGE, handoff.TASK):
        return ['unknown_pack_stage']
    try:
        if task == handoff.TASK:
            got = _receipt(snapshot, task, handoff.READ, claim, metadata.get('call_id'))['handoff']
            if digest(handoff.resolve(root, snapshot, got['triage_call_id'])) != digest(got):
                raise WorkspaceError('stale_handoff_evidence')
        elif task == gate.TRIAGE:
            report = _receipt(snapshot, task, gate.DIAGNOSE, claim, metadata.get('call_id'))['diagnosis']
            live = diagnosis(root, snapshot, report['gate_call_id'])
            if live['disposition'] != 'no_ejection' or digest(live) != digest(report):
                raise WorkspaceError('unresolved_triage')
        elif task == gate.TASK:
            got = _receipt(snapshot, task, gate.TOOL, claim, metadata.get('call_id'))['gate']
            return gate.verify(root, snapshot, got)
        else:
            receipt = _receipt(snapshot, task, TOOL, claim, metadata.get('call_id'))['assembly']
            selected = _accepted(snapshot, receipt['intake_call_id'])
            storage = QueueStorage(Database.for_profile(root), 'develop')
            saved = storage.read(identity='train-assembly:' + snapshot['run_id'])
            if not saved or saved['assembly'] != receipt:
                return ['missing_assembly_checkpoint']
            _validate(root, selected, _context(snapshot, receipt['intake_call_id'], selected), receipt)
    except (KeyError, OSError, ValueError, RuntimeError, StopIteration):
        return ['unverified_assembly']
    return []


def subset_tree(root, inputs, probe, saved, authorize):
    """Isolate each probe; never adopt an existing tree without its native receipt."""
    _, _, selected, version = inputs
    ids = probe['ordered_source_run_ids']
    cars = [car for car in selected['cars'] if car['source_run_id'] in ids]
    if not 0 < len(ids) < len(selected['cars']) or [c['source_run_id'] for c in cars] != ids:
        raise WorkspaceError('invalid_pack_subset')
    subset = dict(selected, cars=cars, ordered_source_run_ids=ids, pack_run_id='probe-' + probe['probe_id'])
    repo, path, vcs = _workspace(root, subset)
    if saved is None:
        if not authorize:
            raise WorkspaceError('missing_subset_receipt')
        saved = _assemble((repo, path, vcs), subset, version, authorize)
    if saved['status'] != 'assembled' or saved['workspace_digest'] != _identity(repo, path):
        raise WorkspaceError('unverified_subset_tree')
    proof = _proof(path, subset, saved['head_sha'], version)
    if saved != {**proof, 'workspace_digest': _identity(repo, path)}:
        raise WorkspaceError('stale_subset_tree')
    return saved, repo
