"""Adjudicate Checkout against the caller's frozen Run definition."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path
from typing import Any, Protocol, cast
from uuid import uuid4

from ..connectors.git.git_experiment import EXPERIMENT_ACCEPTANCE
from ..connectors.git.workspace import WorkspaceError, bound_worktree
from ..connectors.github.github_delivery import DELIVERY_ACCEPTANCE
from ..connectors.multica.multica_intake import METHOD as MULTICA_INTAKE_RECEIPT
from ..connectors.multica.multica_intake import verify_receipt as verify_intake_receipt
from ..workflows.development import builtin_development as builtin
from ..workflows.development import builtin_pipeline as pipeline
from ..workflows.development import development_delivery as development
from ..workflows.math_paper import math_workflow
from ..workflows.math_paper.builtin_math_paper import PLAN as MATH_PAPER_PLAN
from ..workflows.math_paper.math_landing import LAND as MATH_PAPER_LAND
from ..workflows.release_promote import release_promotion as promotion
from .checkout_evidence import (
    Value,
    file_digests,
    has_success_payload,
    self_test_verifier,
    validate,
    validate_file,
    validate_url,
)
from .checkout_evidence import (
    is_text as _text,
)
from .checkout_evidence import (
    nonzero_exit as _nonzero_exit,
)
from .run_store import RunConflictError, normalize_summary
from .session_binding import (
    Caller,
    ControlDenied,
    SessionBinding,
    active_block,
    require_controller,
    require_current_turn,
    require_execution,
    run_view,
)
from .workflow_registry import ContextVerifier, RevisionPlan, WorkflowHooks, WorkflowRegistry

__all__ = ['ACTIONS', 'BUILTIN_ACCEPTANCE', 'RECOVERY', 'Checkout', 'has_success_payload']

Row = dict[str, Any]
Verifier = Callable[..., Any]
_file = validate_file
_url = validate_url


class _Store(Protocol):
    def commit(self, run_id: str, *, expected_revision: int, task_states: Mapping[str, str], decision: Row,
               control: Row | None = None, summary: str | None = None) -> Row: ...


class _Binding(Protocol):
    profile_root: Path
    store: _Store

    def bound_run(self, caller: Caller) -> Row: ...


ACTIONS = ('claim', 'attempt', 'success', 'fail', 'revise')
RECOVERY = ('Read the committed receipt with evolis_list(instance="workflow_run", task_name=…). '
            'Do not resend Checkout automatically, even if the task is still R.')
def _receipt(snapshot: Row, decision: Row, revision: int) -> Row:
    return {**decision, 'run_id': snapshot['run_id'], 'revision': revision}


def _decisions(snapshot: Row, *, task_name: str | None = None, call_id: str | None = None,
               turn_id: str | None = None) -> Iterator[Row]:
    for revision in range(snapshot['revision'], 0, -1):
        record = snapshot['decisions'][revision - 1]
        if (record.get('kind') == 'checkout'
                and (task_name is None or record['task_name'] == task_name)
                and (call_id is None or record.get('call_id') == call_id)
                and (turn_id is None or record.get('turn_id') == turn_id)):
            yield _receipt(snapshot, record, revision)


def _revision_block(context: _Submission) -> Row | None:
    """Authorize abandoning a candidate, not resuming the blocked claim."""
    snapshot, caller, task_name = context.snapshot, context.caller, context.task_name
    if not (claim_id := context.claim.get('claim_id')):
        raise ControlDenied(f'Claim {task_name} before requesting revision.')
    if context.before != 'B':
        require_execution(snapshot, caller, task_id=task_name, claim_id=claim_id)
        return None
    # Reuse the claim checks without publishing an intermediate R or enabling
    # any forward operation while the block is in force.
    running = {**snapshot, 'task_states': {**snapshot['task_states'], task_name: 'R'}}
    require_execution(running, caller, task_id=task_name, claim_id=claim_id)
    wait = cast('Row | None', active_block(snapshot, task_name, claim_id, context.binding_id))
    if not wait:
        raise ControlDenied('Revision requires a recorded blocker for the current claim.')
    block = {key: wait[key] for key in ('kind', 'claim_id', 'binding_id', 'turn_id', 'call_id', 'request_id')
             if key in wait}
    if wait['kind'] == 'checkout':
        if wait.get('action') == 'blocked':
            block['reason'] = wait['metadata']['reason']
        elif wait.get('external_question'):
            block['external_question'] = wait['external_question']
        else:
            raise ControlDenied('Revision requires a recorded blocker for the current claim.')
    return block


@dataclass
class _Submission:
    caller: Caller
    snapshot: Row
    control: Row
    node: Row
    action: str
    metadata: Row
    evidence: Row
    hooks: WorkflowHooks
    claim: Row = field(init=False)

    def __post_init__(self) -> None:
        self.claim = self.control['claims'].get(self.task_name, {})

    @property
    def task_name(self) -> str:
        return self.node['id']

    @property
    def before(self) -> str:
        return self.snapshot['task_states'][self.task_name]

    @property
    def binding_id(self) -> str:
        return self.control['binding']['binding_id']

    def close_claim(self) -> None:
        del self.control['claims'][self.task_name]


@dataclass
class _Outcome:
    state: str = 'R'
    missing: list[str] = field(default_factory=list[str])
    verified: Row = field(default_factory=Row)
    facts: Row = field(default_factory=Row)
    states: dict[str, str] | None = None


@dataclass(frozen=True)
class _Correlation:
    call_id: str | None
    turn_id: str | None


class Checkout:
    def __init__(self, binding: SessionBinding, acceptance: Mapping[str, Verifier], *,
                 registry: WorkflowRegistry | None = None) -> None:
        self.binding = cast('_Binding', binding)
        self.registry = registry or binding.registry or _BUILTIN_REGISTRY
        self.acceptance = _with_self_test_registry(acceptance, self.registry)

    def record_evidence(self, caller: Caller, task_name: str, metadata: Row, evidence: Row, *,
                        turn_id: str | None = None) -> Row:
        """Commit a candidate success payload, without running a verifier or changing state."""
        snapshot = self.binding.bound_run(caller)
        control = cast('Row', require_controller(snapshot, caller))
        claim_id = control['claims'].get(task_name, {}).get('claim_id')
        if not claim_id:
            raise ControlDenied('An effective claim is required.')
        require_execution(snapshot, caller, task_id=task_name, claim_id=claim_id)
        require_current_turn(self.binding.store, snapshot, turn_id)
        nodes: list[Row] = snapshot['definition']['tasks']
        task: Row = next(node['task'] for node in nodes if node['id'] == task_name)
        rules: dict[str, Row] = dict(task.get('checkout', ()))
        root = self.binding.profile_root.resolve() / 'evolis' / 'evidence' / snapshot['run_id']
        if not evidence or not all(_text(key) for key in (*metadata, *evidence)):
            raise ValueError('Supply at least one named Evidence reference and nonempty keys.')
        missing, verified, values = validate(rules.get('success', {}), metadata, evidence, root)
        digests = file_digests(values, missing) if not missing else {}
        if missing:
            return {'recorded': False, 'missing': missing}
        decision: Row = {'kind': 'checkout_evidence', 'task_name': task_name, 'claim_id': claim_id,
                    'binding_id': control['binding']['binding_id'], 'tool_name': 'evolis_record_evidence',
                    'metadata': metadata, 'evidence': verified}
        if turn_id is not None:
            decision['turn_id'] = turn_id
        if digests:
            decision['evidence_file_digests'] = digests
        committed = self.binding.store.commit(snapshot['run_id'], expected_revision=snapshot['revision'],
                                              task_states={}, decision=decision)
        return {'recorded': True, 'run_id': snapshot['run_id'], 'revision': committed['revision'],
                'task_name': task_name}

    def receipt(self, caller: Caller, task_name: str, call_id: str | None = None) -> Row:
        """Read-only recovery; a missing receipt does not prove an in-flight write failed."""
        snapshot = self.binding.bound_run(caller)
        if task_name not in snapshot['task_states']:
            raise ValueError('Task does not exist in the bound Run.')
        receipts = _decisions(snapshot, task_name=task_name, call_id=call_id)
        matches = list(receipts) if call_id else list(islice(receipts, 1))
        return {'run_id': snapshot['run_id'], 'revision': snapshot['revision'],
                'state': snapshot['task_states'][task_name], 'receipts': matches, 'recovery': RECOVERY}

    def submit(self, caller: Caller, task_name: str, action: str, metadata: Row | None = None,
               evidence: Row | None = None, *, call_id: str | None = None, turn_id: str | None = None) -> Row:
        metadata, evidence = _submission_payload(task_name, action, metadata, evidence)
        snapshot = self.binding.bound_run(caller)
        control = cast('Row', require_controller(snapshot, caller))
        nodes: list[Row] = snapshot['definition']['tasks']
        node = next((node for node in nodes if node['id'] == task_name), None)
        if node is None:
            raise ValueError('Task does not exist in the bound Run.')
        if control.get('execution_allowed') is not True:
            raise ControlDenied('Run execution is not permitted.')
        require_current_turn(self.binding.store, snapshot, turn_id)
        context = _Submission(caller, snapshot, control, node, action, metadata, evidence,
                              self.registry.hooks(snapshot['definition']['id']))
        if call_id and turn_id:
            old = next(_decisions(snapshot, call_id=call_id, turn_id=turn_id), None)
            if old is not None:
                if (old['action'], old['task_name'], old['binding_id']) != (action, task_name, context.binding_id):
                    raise ControlDenied('This host call already has a different Checkout receipt.')
                return self._result(snapshot, old)
        outcome = self._adjudicate(context)
        return self._commit(context, outcome, _Correlation(call_id, turn_id))

    def _adjudicate(self, context: _Submission) -> _Outcome:
        if context.action == 'revise':
            return self._revise(context)
        if context.action == 'claim':
            require_execution(context.snapshot, context.caller, task_id=context.task_name)
            context.claim = {'claim_id': uuid4().hex, 'binding_id': context.binding_id}
            context.control['claims'][context.task_name] = context.claim
            return _Outcome()
        return self._evaluate(context)

    def _revise(self, context: _Submission) -> _Outcome:
        policy = context.hooks.revise_policy
        if policy is None:
            raise ControlDenied(_REVISION_DENIED)
        authorized = False
        blocked: Row | None = None

        def authorize(*, allow_blocked: bool = True) -> str:
            nonlocal authorized, blocked
            if allow_blocked:
                blocked = _revision_block(context)
            else:
                if not context.claim.get('claim_id'):
                    raise ControlDenied('Claim the current Task before requesting revision.')
                require_execution(context.snapshot, context.caller, task_id=context.task_name,
                                  claim_id=context.claim['claim_id'])
            authorized = True
            return context.claim['claim_id']

        plan: RevisionPlan = policy(_RevisionRequest(self.binding.profile_root, context.snapshot, context.task_name,
                                                     context.metadata, context.evidence, authorize))
        if not authorized:
            raise ControlDenied('Revision policy did not authorize the current claim.')
        context.metadata = plan.metadata
        context.close_claim()
        facts = dict(plan.facts or {})
        if blocked is not None:
            facts['superseded_block'] = blocked
        return _Outcome('C', facts=facts, states=plan.states)

    def _evaluate(self, context: _Submission) -> _Outcome:
        snapshot, action = context.snapshot, context.action
        claim_id: str | None = context.claim.get('claim_id')
        if not claim_id:
            raise ControlDenied('An effective claim is required.')
        require_execution(snapshot, context.caller, task_id=context.task_name, claim_id=claim_id)
        task: Row = context.node['task']
        rules: dict[str, Row] = dict(task.get('checkout', ()))
        rule = rules.get(action, {})
        methods: list[str] = list(rule.get('methods', ()))
        if action == 'success':
            methods = list(dict.fromkeys([*cast('list[str]', task['acceptance']), *methods]))
        root = self.binding.profile_root.resolve() / 'evolis' / 'evidence' / snapshot['run_id']
        missing, verified, values = validate(rule, context.metadata, context.evidence, root)
        digests = file_digests(values, missing) if action == 'attempt' and not missing else {}
        if action == 'fail' and not methods:
            missing.append('failure condition: Task does not define a failure verifier')
        gate = context.hooks.success_gate
        if not missing and action == 'success' and gate is not None:
            missing.extend(gate(self.binding.profile_root, snapshot, context.task_name, claim_id, context.metadata))
        outcome = _Outcome(missing=missing, verified=verified)
        if not missing:
            self._verify(context, methods, values, outcome)
        if outcome.state != 'E' and not missing:
            if action in ('success', 'fail'):
                outcome.state = 'S' if action == 'success' else 'F'
                context.close_claim()
            elif digests:
                outcome.facts['evidence_file_digests'] = digests
        return outcome

    def _verify(self, context: _Submission, methods: list[str], values: dict[str, Value], outcome: _Outcome) -> None:
        for name in methods:
            try:
                method = self.acceptance[name]
                args = (json.loads(json.dumps(context.metadata)), dict(values))
                if isinstance(method, ContextVerifier):
                    issues = method(context.snapshot, context.task_name, context.claim['claim_id'], *args)
                else:
                    issues = method(*args)
                if not isinstance(issues, (tuple, list)) or not all(_text(x) for x in cast('list[object]', issues)):
                    raise ValueError('invalid verifier response')
                outcome.missing.extend(f'{name}: {issue}' for issue in cast('list[str]', issues))
            except Exception:
                outcome.state = 'E'
                outcome.facts['error'] = f'Acceptance method {name} could not run or returned an invalid result.'
                break

    def _commit(self, context: _Submission, outcome: _Outcome, ids: _Correlation) -> Row:
        snapshot, task_name = context.snapshot, context.task_name
        states = outcome.states if outcome.states is not None else {task_name: outcome.state}
        if outcome.state == 'S':
            _unlock_successors(snapshot, states)
        decision: Row = {'kind': 'checkout', 'task_name': task_name, 'action': context.action,
                         'from': context.before, 'to': outcome.state, 'task_states': states,
                         'binding_id': context.binding_id, 'claim_id': context.claim['claim_id'],
                         'call_id': ids.call_id, 'turn_id': ids.turn_id, 'metadata': context.metadata,
                         'evidence': outcome.verified, 'missing': outcome.missing}
        if outcome.facts.keys() & decision.keys():
            raise ValueError('Revision policy cannot override Checkout receipt fields.')
        decision.update(outcome.facts)
        try:
            committed = self.binding.store.commit(snapshot['run_id'], expected_revision=snapshot['revision'],
                                                  task_states=states, decision=decision, control=context.control,
                                                  summary=_intake_summary(context, outcome))
        except (RunConflictError, OSError):
            # Never replay the mutation. The caller can correlate by the original host call ID.
            return {'error': 'Checkout commit not confirmed.', 'run_id': snapshot['run_id'],
                    'task_name': task_name, 'call_id': ids.call_id, 'turn_id': ids.turn_id, 'recovery': RECOVERY}
        return self._result(committed, _receipt(committed, committed['decisions'][-1], committed['revision']))

    def _result(self, snapshot: Row, receipt: Row) -> Row:
        return {'accepted': not (receipt['missing'] or receipt.get('error')),
                'receipt': receipt, 'current': run_view(snapshot, registry=self.registry)}


def _is_external_question(metadata: object) -> bool:
    return isinstance(metadata, dict) and 'external_question' in metadata


def _submission_payload(task_name: str, action: str, metadata: object, evidence: object) -> tuple[Row, Row]:
    if action == 'blocked' or (action == 'attempt' and _is_external_question(metadata)):
        raise ValueError('Use evolis_ask for a concrete interaction, or continue the task.')
    if not _text(task_name) or action not in ACTIONS:
        raise ValueError('Expected task_name and one of ' + ', '.join(ACTIONS) + '.')
    payload = (Row() if metadata is None else metadata, Row() if evidence is None else evidence)
    if any(not isinstance(arg, dict) or not all(_text(key) for key in cast('Row', arg)) for arg in payload):
        raise ValueError('metadata and evidence must be JSON objects with nonempty keys.')
    # Detach model input before passing it to any trusted acceptance method.
    detached = cast('list[Row]', json.loads(json.dumps(payload, allow_nan=False)))
    if action == 'claim' and any(detached):
        raise ValueError('claim does not accept metadata or evidence.')
    return detached[0], detached[1]


def _unlock_successors(snapshot: Row, states: dict[str, str]) -> None:
    projected: dict[str, str] = {**snapshot['task_states'], **states}
    nodes: list[Row] = snapshot['definition']['tasks']
    for successor in nodes:
        sid: str = successor['id']
        if projected[sid] == 'C' and all(projected[p] == 'S' for p in cast('list[str]', successor['rely'])):
            states[sid] = 'P'


def _intake_summary(context: _Submission, outcome: _Outcome) -> str | None:
    if (context.task_name, context.action, outcome.state) != ('intake', 'success', 'S'):
        return None
    content: object = context.metadata.get('work_content')
    if not context.snapshot.get('summary') and isinstance(content, str):
        first_line = next((line for line in content.splitlines() if line.strip()), '')
        return normalize_summary(first_line, truncate=True)
    return None


# Interim built-in composition: keep the established import edges so the same
# Checkout API is available to both the host package and the standalone plugin.
_REVISION_DENIED = 'Revision requires a current review, acceptance or landing claim and a reason only.'
_MAX_REASON = 1024


@dataclass(frozen=True)
class _RevisionRequest:
    root: Path
    snapshot: Row
    task: str
    metadata: Row
    evidence: Row
    authorize: Callable[..., str]


def _reason_only(request: _RevisionRequest) -> bool:
    reason: object = request.metadata.get('reason')
    return (set(request.metadata) == {'reason'} and not request.evidence and _text(reason)
            and len(reason) <= _MAX_REASON)


def _revise_development(request: _RevisionRequest) -> RevisionPlan:
    snapshot, task = request.snapshot, request.task
    if not pipeline.enabled(snapshot) or task not in ('review', 'acceptance', 'landing') or not _reason_only(request):
        raise ControlDenied(_REVISION_DENIED)
    request.authorize()
    if task == 'landing' and _landing_write_outstanding(snapshot):
        raise ControlDenied('Read back the outstanding merge before revising this Run.')
    states = {'develop': 'P', **dict.fromkeys(('review', 'acceptance', 'landing', 'report'), 'C')}
    return RevisionPlan(states, request.metadata)


def _landing_write_outstanding(snapshot: Row) -> bool:
    head = cast('Callable[[Row], str]', pipeline.current_head)
    reserved = cast('Callable[[Row, str, str], bool]', pipeline._reserved)
    return any(reserved(snapshot, pipeline.LAND, prefix + head(snapshot))
               for prefix in ('merge:', 'multica-maintainer:'))


def _revise_promotion(request: _RevisionRequest) -> RevisionPlan:
    snapshot, task = request.snapshot, request.task
    if task not in ('review', promotion.STAGES[promotion.LAND]) or not _reason_only(request):
        raise ControlDenied('Promotion revision requires a current review or land-promote claim and a reason only.')
    request.authorize()
    cwd = bound_worktree(snapshot.get('workspace'), None)
    candidate = promotion.revision_candidate(snapshot, cwd)
    states = {promotion.STAGES[promotion.VERIFY]: 'P', task: 'C'}
    if 'review' in snapshot['task_states']:
        states.update(review='C', **{'land-promote': 'C'})
    return RevisionPlan(states, request.metadata, {'promotion_revision': candidate})


def _revise_paper(request: _RevisionRequest) -> RevisionPlan:
    if request.evidence:
        raise ControlDenied(_REVISION_DENIED)
    claim = request.authorize(allow_blocked=False)
    math_workflow.confirm_review(request.root, request.snapshot, request.task, claim,
                                 request.metadata, 'revision_required')
    revise = cast('Callable[[Row, str, str, Row], tuple[dict[str, str], Row]]', math_workflow.revision)
    states, metadata = revise(request.snapshot, request.task, claim, request.metadata)
    return RevisionPlan(states, metadata)


def _paper_success_gate(root: Path, snapshot: Row, task: str, claim: str, metadata: Row) -> list[str]:
    if task == 'review':
        try:
            math_workflow.confirm_review(root, snapshot, task, claim, metadata, 'approved')
        except WorkspaceError as exc:
            return [f'Current human PDF decision: {exc}']
    return []


_SELF_TEST_METHOD = 'evolis.verification_passed'


def _with_self_test_registry(acceptance: Mapping[str, Verifier], registry: WorkflowRegistry) -> Mapping[str, Verifier]:
    if acceptance.get(_SELF_TEST_METHOD) is BUILTIN_ACCEPTANCE[_SELF_TEST_METHOD] and registry is not _BUILTIN_REGISTRY:
        return {**acceptance, _SELF_TEST_METHOD: self_test_verifier(registry)}
    return acceptance


def _builtin_registry() -> WorkflowRegistry:
    registry = WorkflowRegistry()
    contextual: dict[str, Verifier] = {
        **builtin.ACCEPTANCE, **pipeline.ACCEPTANCE, **EXPERIMENT_ACCEPTANCE, **DELIVERY_ACCEPTANCE,
        **development.ACCEPTANCE, MULTICA_INTAKE_RECEIPT: verify_intake_receipt,
        **{key: pipeline.StageVerifier(tool) for key, tool in promotion.PACK.methods().items()},
        'evolis.math_paper_plan': pipeline.StageVerifier(MATH_PAPER_PLAN),
        'evolis.math_paper_landing': pipeline.StageVerifier(MATH_PAPER_LAND),
    }
    for kind, stages in (('release', promotion.STAGES), ('math_paper', math_workflow.STAGES)):
        contextual.update({f'evolis.{kind}_{stage.replace("-", "_")}': pipeline.StageVerifier(tool)
                           for tool, stage in stages.items()})
    registry.register('core-checkout', WorkflowHooks(), verifiers={
        **{name: ContextVerifier(method) for name, method in contextual.items()},
        'evolis.nonzero_exit': _nonzero_exit,
        _SELF_TEST_METHOD: self_test_verifier(registry),
    })
    self_test = cast('Callable[[Row, Row], list[str]]', builtin.verify_self_test)
    for workflow in pipeline.WORKFLOWS:
        registry.register(workflow, WorkflowHooks(revise_policy=_revise_development, self_test=self_test))
    registry.register(promotion.PACK.intake.WORKFLOW, WorkflowHooks(success_gate=promotion.PACK.success_gate))
    registry.register(promotion.WORKFLOW, WorkflowHooks(revise_policy=_revise_promotion))
    registry.register(math_workflow.paper.WORKFLOW,
                      WorkflowHooks(revise_policy=_revise_paper, success_gate=_paper_success_gate))
    return registry


_BUILTIN_REGISTRY = _builtin_registry()
BUILTIN_ACCEPTANCE = _BUILTIN_REGISTRY.verifiers()
