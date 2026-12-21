"""Replay verified comparison evidence; only the next selected subset may be built or sent."""

from ..connectors.git.workspace import WorkspaceError  # noqa: TID252 - relocatable Hermes payload
from . import actions, comparison, disposition, isolation, pack_await, trigger
from .graph import digest

__all__ = ['PREPARE', 'TOOLS', 'execute']

PREPARE = 'train_pack_subset_prepare'
TOOLS = (PREPARE, trigger.SUB_START, trigger.SUB_READ, disposition.READ, isolation.APPLY)
_LOCKED = dict(ready=False, dispatchable=False, ejection_authorized=False)


def _receipt(snapshot, base, tool, key):
    found = None
    for row in snapshot['decisions']:
        if (row['kind'] != 'task_tool_finished' or row.get('tool_name') != tool or row.get('status') != 'ok'
                or row['result'].get('probe_id') != key):
            continue
        result = row['result']
        if (any(row[k] != base[k] for k in ('claim_id', 'binding_id', 'task_name'))
                or result.get('gate_call_id') != base['gate_call_id'] or row.get('late_after_stop')
                or row.get('late_after_takeover') or found is not None and found != result):
            raise WorkspaceError('stale_probe_receipt')
        found = result
    return found


def _baseline(root, snapshot, base):
    receipt = _receipt(snapshot, base, trigger.BASE_READ, base['probe_id'])
    if not receipt or receipt.get('baseline_passed') is not True:
        raise WorkspaceError('passing_baseline_read_required')
    proof = pack_await.proof(root, snapshot, base)
    if proof['status'] != 'passed' or receipt['baseline'] != {**proof, 'triage': 'baseline_only'}:
        raise WorkspaceError('stale_baseline_read')
    return proof


def _prepare(context, probe, history, authorize):
    root, snapshot, inputs, assemble = context
    base = inputs[0]
    receipt = _receipt(snapshot, base, PREPARE, probe['probe_id'])
    saved = receipt['subset_tree'] if receipt else None
    tree, repo = assemble(root, inputs, probe, saved, authorize)
    record = dict(tree, **{k: base[k] for k in ('pack_run_id', 'operation_id', 'base_sha', 'selection_digest')})
    policy = actions.plan(repo, snapshot, record, base['assembly_call_id'], base['claim_id'])
    if any(policy[k] != base[k] for k in ('workflow_sha256', 'policy_sha256', 'binding_epoch', 'stop_revision')):
        raise WorkspaceError('stale_subset_policy')
    intent = dict(base, **probe, phase='subset', head_sha=tree['head_sha'], tree_sha=tree['tree_sha'],
                  subset_digest=digest(tree), history_digest=digest(history),
                  previous_run_id=history[-1]['pin']['actions_run_id'])
    del intent['trigger_id']
    plan = {**intent, 'trigger_id': digest(intent)}
    result = dict(**_LOCKED, plan=plan, subset_tree=tree, gate_call_id=plan['gate_call_id'], probe_id=plan['probe_id'])
    if receipt is not None and result != receipt:
        raise WorkspaceError('stale_probe_receipt')
    return result


def _read(context, plan, observed, history) -> dict:
    root, snapshot, inputs, _ = context
    proof = pack_await.proof(root, snapshot, plan)
    proof['triage'] = 'subset_only'
    verdict = 'passed' if proof['status'] == 'passed' else 'failed'
    observed.append((plan['probe_id'], verdict))
    progress = comparison.advance(inputs[1], observed)
    result: dict = dict(**_LOCKED, gate_call_id=plan['gate_call_id'], probe_id=plan['probe_id'], subset=proof,
                  progress=progress, history_digest=plan['history_digest'])
    if candidate := progress['candidate']:
        result['disposition_offer'] = disposition.offer(inputs, [*history, proof], observed, candidate)
    return result


def _check_prefix(snapshot, history, current):
    # Only validated earlier waits and this exact in-flight intent may precede a send.
    prior = ['pack:' + proof['trigger_id'] for proof in history[1:]]
    actual = [d.get('write_key') for d in snapshot['decisions']
              if d['kind'] == 'delivery_write_intent' and d.get('tool_name') == trigger.SUB_START]
    if actual not in (prior, [*prior, 'pack:' + current['trigger_id']]):
        raise WorkspaceError('unreconciled_subset_intent')


def _walk(context, args, tool, authorize=None):
    root, snapshot, inputs, _ = context
    base, checks = inputs[:2]
    history = [_baseline(root, snapshot, base)]
    observed = [(base['probe_id'], 'passed')]
    progress = comparison.advance(checks, observed)
    while probe := progress['next_probe']:
        key = probe['probe_id']
        saved = _receipt(snapshot, base, trigger.SUB_READ, key)
        if not saved and tool != PREPARE and args['probe_id'] != key:
            raise WorkspaceError('unexpected_subset_probe')
        prepared = _prepare(context, probe, history, authorize if tool == PREPARE and not saved else None)
        if not saved and tool != trigger.SUB_READ:
            _check_prefix(snapshot, history, prepared['plan'])
            return prepared
        result = _read(context, prepared['plan'], observed, history)
        if saved and result != saved:
            raise WorkspaceError('stale_subset_read')
        if tool == trigger.SUB_READ and args['probe_id'] == key:
            return result
        history.append(result['subset'])
        progress = result['progress']
    raise WorkspaceError('comparison_closed')


def _replay(root, snapshot, args, assembly):
    inputs = assembly.probe_inputs(root, snapshot, args['gate_call_id'])
    result = _walk((root, snapshot, inputs, assembly.subset_tree), args, trigger.SUB_READ)
    return result, inputs[2]


def execute(root, snapshot, tool, args, authorize, **context):
    assembly = context['assembly']
    if tool == isolation.APPLY:
        return isolation.apply(root, snapshot, args, authorize, lambda: _replay(root, snapshot, args, assembly))
    fields = {'gate_call_id'} if tool == PREPARE else {'gate_call_id', 'probe_id'}
    if tool == disposition.READ:
        fields.add('interaction_id')
    if args.keys() != fields:
        raise WorkspaceError('invalid_subset_request')
    authorize()

    def current():
        inputs = assembly.probe_inputs(root, snapshot, args['gate_call_id'])
        return root, snapshot, inputs, assembly.subset_tree

    if tool == disposition.READ:
        result = _walk(current(), args, trigger.SUB_READ)
        answer = disposition.readback(snapshot, result, args['interaction_id'])
        authorize()
        return dict(**_LOCKED, disposition=answer)
    result = _walk(current(), args, tool, authorize)
    authorize()
    if tool != trigger.SUB_START:
        return result

    def checked(**options):
        options.pop('resume_write', None)
        if not options and _walk(current(), args, tool) != result:
            raise WorkspaceError('stale_subset_inputs')
        authorize(**options)

    return trigger.begin(snapshot, result['plan'], checked, context.get('host'), profile_root=root)
