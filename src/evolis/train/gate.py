"""Bind an accepted assembly to a host-authorized Pack attempt or an untriggered conflict."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..connectors.git.workspace import WorkspaceError  # noqa: TID252 - relocatable Hermes payload
from . import actions, assembly, comparison, pack_await, subset, trigger
from .graph import digest

__all__ = ['BASE_READ', 'BASE_START', 'STARTS', 'baseline_plan', 'DIAGNOSE', 'PLAN', 'START', 'TASK', 'TOOL',
           'TRIAGE', 'TRIAGE_TOOLS', 'diagnose', 'disposition', 'execute',
           'local_history', 'verify']

TASK, TOOL, START = trigger.TASK, trigger.TOOL, trigger.START
PLAN = 'train_pack_gate_plan'
TRIAGE = trigger.TRIAGE
BASE_READ, BASE_START = trigger.BASE_READ, trigger.BASE_START
STARTS = tuple(trigger.ROUTES)
DIAGNOSE = 'train_pack_diagnose'
TRIAGE_TOOLS = (DIAGNOSE, BASE_START, BASE_READ, *subset.TOOLS)


def local_history(decisions):
    """Unknown tools and any external intent invalidate the no-trigger proof."""
    tools = {assembly.intake.TASK: (assembly.intake.TOOL,), assembly.TASK: (assembly.TOOL,), TASK: (TOOL, PLAN),
             TRIAGE: (DIAGNOSE,)}
    for row in decisions:
        if row['kind'] in {'await_operation', 'external_operation_started', 'external_operation_finished',
                           'delivery_write_intent'}:
            return False
        if row['kind'] in {'task_tool_started', 'task_tool_finished'} and (
                row.get('tool_name') not in tools.get(row.get('task_name'), ())):
            return False
    return True


def _read(root, snapshot, call, claim=None):
    if any(r['kind'] == 'external_operation_finished' for r in snapshot['decisions']):
        record, repo = assembly.accepted_assembly(root, snapshot, call)
        return pack_await.proof(root, snapshot, actions.plan(repo, snapshot, record, call, claim))
    if not local_history(snapshot['decisions']):
        raise WorkspaceError('unverified_gate_history')
    record, _ = assembly.accepted_assembly(root, snapshot, call)
    if record['status'] != 'conflict_for_triage':
        raise WorkspaceError('actions_receipt_required')
    return dict(status='not_triggered_conflict', triggered=False, dispatchable=False,
                pack_run_id=snapshot['run_id'], operation_id=record['operation_id'], base_sha=record['base_sha'],
                assembly_call_id=call, assembly_digest=digest(record), conflict_digest=record['conflict_digest'],
                gate_claim_id=claim or snapshot['control']['claims'][TASK]['claim_id'])


def baseline_plan(original, proof, checks, tree):
    scope = checks['scope']
    intent = dict(original, phase='baseline', task_name=TRIAGE, claim_id=scope['triage_claim_id'],
                  original_trigger_id=original['trigger_id'], original_run_id=proof['pin']['actions_run_id'],
                  original_workflow_id=proof['pin']['workflow_id'], gate_call_id=scope['gate_call_id'],
                  gate_digest=scope['gate_digest'], probe_id=checks['probes'][0]['probe_id'],
                  head_sha=original['base_sha'], tree_sha=tree)
    del intent['trigger_id']
    return {**intent, 'trigger_id': digest(intent)}


def _triage(root, snapshot, tool, args, authorize, **context):
    if args.keys() != {'gate_call_id'}:
        raise WorkspaceError('invalid_gate_request')
    call = args['gate_call_id']
    authorize()
    if tool == DIAGNOSE:
        report = assembly.diagnosis(root, snapshot, call)
        authorize()
        return {'ready': report['disposition'] == 'no_ejection', 'diagnosis': report}
    plan = assembly.baseline(root, snapshot, call)
    if tool == BASE_READ:
        proof = pack_await.proof(root, snapshot, plan)
        proof['triage'] = 'baseline_only'
        authorize()
        return dict(ready=False, dispatchable=False, ejection_authorized=False, probe_id=plan['probe_id'],
                    baseline=proof, gate_call_id=call, baseline_passed=proof['status'] == 'passed')

    def checked(**options):
        options.pop('resume_write', None)
        if not options and assembly.baseline(root, snapshot, call) != plan:
            raise WorkspaceError('stale_baseline_inputs')
        authorize(**options)

    return trigger.begin(snapshot, plan, checked, context.get('host'), profile_root=root)


def execute(root: Path, snapshot: dict[str, Any], _cwd: Path | None, tool: str,
            args: dict[str, Any], authorize: Callable[[], None], **context: Any) -> dict[str, Any]:
    if tool in TRIAGE_TOOLS and _cwd is None:
        handler = subset.execute if tool in subset.TOOLS else _triage
        return handler(root, snapshot, tool, args, authorize, assembly=assembly, **context)
    if tool not in (TOOL, PLAN, START) or _cwd is not None or args.keys() != {'assembly_call_id'}:
        raise WorkspaceError('invalid_gate_request')
    authorize()
    call = args['assembly_call_id']
    if tool == START:
        record, repo = assembly.accepted_assembly(root, snapshot, call)
        plan = actions.plan(repo, snapshot, record, call)

        def checked(**options):
            if options.pop('resume_write', False):
                authorize()
                return
            if not options:
                current, path = assembly.accepted_assembly(root, snapshot, call)
                if actions.plan(path, snapshot, current, call) != plan:
                    raise WorkspaceError('stale_pack_intent')
            authorize(**options)

        return trigger.begin(snapshot, plan, checked, context.get('host'), profile_root=root)
    if tool == PLAN:
        if not local_history(snapshot['decisions']):
            raise WorkspaceError('unverified_gate_history')
        record, repo = assembly.accepted_assembly(root, snapshot, call)
        plan = actions.plan(repo, snapshot, record, call)
        authorize()
        return {'ready': False, 'triggered': False, 'dispatchable': False, 'plan': plan}
    proof = _read(root, snapshot, call)
    authorize()
    return {'ready': True, 'gate': proof}


def diagnose(root, snapshot, accepted, proof, source_ids):
    """Propose same-base comparisons only; a red job is not proof against any one car."""
    original = _read(root, snapshot, proof['assembly_call_id'], accepted['claim_id'])
    if digest(original) != digest(proof):
        raise WorkspaceError('gate_receipt_changed')
    report = disposition(accepted, proof, source_ids, snapshot['control']['claims'][TRIAGE]['claim_id'])
    if original['status'] == 'red_for_triage':
        return {**report, 'comparison_plan': comparison.plan(report, original, source_ids)}
    return report


def disposition(accepted, proof, source_ids, claim):
    green = proof['status'] == 'passed'
    comparisons = [] if green else [dict(candidate=[key], remainder=[s for s in source_ids if s != key])
                                    for key in source_ids]
    return dict(gate_call_id=accepted['metadata']['call_id'], gate_digest=digest(proof),
                triage_claim_id=claim, base_sha=proof['base_sha'],
                status=proof['status'], operation_id=proof['operation_id'], failed_jobs=proof.get('failed_jobs', []),
                disposition='no_ejection' if green else 'comparison_required', comparisons=comparisons,
                ejection_authorized=False, dispatchable=False)


def verify(root: Path, snapshot: dict[str, Any], proof: dict[str, Any]) -> list[str]:
    expected = _read(root, snapshot, proof['assembly_call_id'])
    return [] if digest(proof) == digest(expected) else ['gate_receipt_changed']
