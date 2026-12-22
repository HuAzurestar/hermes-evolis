"""Authorize task tools at admission; late results are facts, not transitions."""

from collections.abc import Callable
from contextlib import nullcontext
from functools import partial
from pathlib import Path
from typing import Any, cast
import re
from subprocess import TimeoutExpired
from uuid import uuid4

# deprecated (POLA-247): frozen direct tool providers; migrate only under the G5 matrix.
from ..workflows.development import builtin_development as builtin
from ..workflows.development import builtin_pipeline as pipeline
from ..workflows.development import development_delivery as development
from ..workflows.math_paper import builtin_math_paper as math_paper
from ..workflows.development import landing
from ..workflows.math_paper import math_landing
from ..workflows.math_paper import math_workflow
from ..workflows.release_promote import release_promotion as promotion
from .secrets import secret_executor
from ..connectors.git.git_experiment import PUBLISH, READ, PublishFailure, execute, is_experiment_tool
from ..connectors.github.github_delivery import (CLEANUP, PUSH, TOOLS as DELIVERY_TOOLS, cleanup_recovery_source,
                              execute as execute_delivery, project_github_scope, push_retry_of, TransientNetworkError)
from ..connectors.multica.multica_intake import (BIND, BINDING_FIELDS, BINDING_IDENTITY, TOOLS as MULTICA_TOOLS, MulticaReadFailure,
                             binding as multica_binding, execute as execute_multica)
from .run_store import RunConflictError
from .task_tool_registry import TaskToolRegistry, TaskToolRoute, TaskToolScope
from .workflow_registry import WorkflowRegistry
from .session_binding import ControlDenied, require_current_turn, require_execution
from ..connectors.git.workspace import GitCommandFailure, WORKSPACE_TOOLS, WorkspaceError, bound_worktree


__all__ = ['TASK_TOOL_REGISTRY', 'WORKSPACE_TOOLS', 'dispatch_task_tool', 'preflight_task_tool']


_Handler = Callable[..., Any]
_HandlerProvider = Callable[[], _Handler]


def _stages(registry: TaskToolRegistry, stages: dict[str, str], handler: _HandlerProvider,
            scope: Callable[[str], TaskToolScope]) -> None:
    for name, task in stages.items():
        registry.register(name, TaskToolRoute(handler, scope(task)))


def _register_connectors(registry: TaskToolRegistry) -> None:
    workspace_tools: dict[str, _Handler] = cast('dict[str, _Handler]', WORKSPACE_TOOLS)
    for name in workspace_tools:
        registry.register(name, TaskToolRoute(partial(workspace_tools.__getitem__, name)))
    for name, task in ((PUBLISH, 'A'), (READ, 'B')):
        scope = TaskToolScope(('github-experiment',), task, f'仅可用于 github-experiment 的节点 {task}',
                              after_workspace=True)
        registry.register(name, TaskToolRoute(lambda: cast('_Handler', execute), scope))
    registry.register(secret_executor.GITHUB_CHECK, TaskToolRoute(lambda: cast('_Handler', secret_executor.execute),
                                                                  needs_git=False))
    for name in MULTICA_TOOLS:
        registry.register(name, TaskToolRoute(lambda: cast('_Handler', execute_multica), needs_git=False))
    for name in DELIVERY_TOOLS:
        registry.register(name, TaskToolRoute(lambda: cast('_Handler', execute_delivery)))


def _register_development(registry: TaskToolRegistry) -> None:
    for name in development.TOOLS | DELIVERY_TOOLS:
        scope = TaskToolScope((development.WORKFLOW,), development.TASKS.get(name),
                              'Tool is scoped to its development delivery Task.')
        route = TaskToolRoute(lambda: cast('_Handler', development.execute), scope)
        if name in development.TOOLS:
            registry.register(name, route)
        else:
            registry.override(development.WORKFLOW, name, route)
    registry.register(builtin.ROLE, TaskToolRoute(lambda: cast('_Handler', builtin.resolve_role), needs_git=False))

    def scope_for(task: str) -> TaskToolScope:
        return TaskToolScope(pipeline.WORKFLOWS, task, 'Tool is scoped to its bundled development stage.')

    _stages(registry, builtin.STAGES, lambda: cast('_Handler', builtin.execute), scope_for)
    _stages(registry, pipeline.STAGES, lambda: cast('_Handler', pipeline.execute), scope_for)


def _register_paper_and_promotion(registry: TaskToolRegistry) -> None:
    paper = (math_paper.WORKFLOW,)
    plan = TaskToolScope(paper, 'plan', 'Tool is scoped to the math-paper plan Task.')
    registry.register(math_paper.PLAN, TaskToolRoute(lambda: cast('_Handler', math_paper.execute_plan), plan))
    land = TaskToolScope(paper, math_landing.TASK, 'Tool is scoped to the protected math-paper landing Task.')
    registry.register(math_landing.LAND, TaskToolRoute(lambda: cast('_Handler', math_landing.execute), land))
    _stages(registry, math_workflow.STAGES, lambda: cast('_Handler', math_workflow.execute),
            lambda task: TaskToolScope(paper, task, 'Tool is scoped to its math-paper stage.'))
    pack, intake = promotion.PACK, promotion.PACK.intake
    assembly = TaskToolScope((intake.WORKFLOW,), pack.TASK, 'Only native pack assembly can build a selection.')
    registry.register(pack.TOOL, TaskToolRoute(lambda: pack.execute, assembly, needs_git=False))
    gate = TaskToolScope((intake.WORKFLOW,), pack.gate.TASK, 'Only native pack gate can read assembly proof.')
    for tool in (pack.gate.TOOL, pack.gate.PLAN, pack.gate.START):
        registry.register(tool, TaskToolRoute(lambda: pack.gate.execute, gate, needs_git=False))
    triage = TaskToolScope((intake.WORKFLOW,), pack.gate.TRIAGE, 'Only native pack triage can diagnose.')
    for tool in pack.gate.TRIAGE_TOOLS:
        registry.register(tool, TaskToolRoute(lambda: pack.gate.execute, triage, needs_git=False))
    handoff = TaskToolScope((intake.WORKFLOW,), pack.handoff.TASK, 'Only native Pack can finalize a handoff.')
    for tool in (pack.handoff.WRITE, pack.handoff.READ):
        registry.register(tool, TaskToolRoute(lambda: pack.handoff.execute, handoff, needs_git=False))
    scope = TaskToolScope((intake.WORKFLOW,), intake.TASK, 'Only native pack intake can claim a selection.')
    registry.register(intake.TOOL, TaskToolRoute(lambda: intake.execute, scope, needs_git=False))
    _stages(registry, promotion.STAGES, lambda: cast('_Handler', promotion.execute),
            lambda task: TaskToolScope((promotion.WORKFLOW,), task, 'Tool is scoped to its release promotion stage.'))


_ROUTES = TaskToolRegistry()
_register_connectors(_ROUTES)
_register_development(_ROUTES)
_register_paper_and_promotion(_ROUTES)
TASK_TOOL_REGISTRY = _ROUTES.capabilities()


def _promotion_retry_fields(live: dict[str, Any], call: dict[str, Any], key: str) -> dict[str, Any]:
    if call['tool_name'] != promotion.LAND or not key.startswith('merge-retry:'):
        return {}
    candidate = promotion.prior(live, promotion.VERIFY)
    head = candidate['head_sha']
    if key != 'merge-retry:' + head or promotion.approval(live, 'merge', candidate) is not None:
        raise ControlDenied('The exact merge approval expired or changed before retry.')
    for row in reversed(live['decisions']):
        if any(row.get(field) != call[field] for field in ('task_name', 'claim_id', 'binding_id')):
            continue
        if row.get('development_approval') or row.get('development_declined'):
            break  # Do not borrow an approval recorded after the first request.
        if (row['kind'] == 'delivery_write_intent' and row.get('tool_name') == promotion.LAND
                and row.get('write_key') == 'merge:' + head and row.get('call_id') == call['call_id']
                and row.get('stop_revision') == live['control'].get('stop_revision')):
            return {'merge_retry_of': row['call_id']}
    raise ControlDenied('Merge retry requires the original live reservation from this call.')


def preflight_task_tool(workflow_id: str, task_name: str, tool_name: str, workspace: str | None) -> str | None:
    """Check the static requirements of the task-tool route, not caller authority."""
    return _ROUTES.preflight(workflow_id, task_name, tool_name, workspace)


def _custom_handler(handler: _Handler, cwd: Path | None, args: dict[str, Any]) -> dict[str, Any]:
    """Call trusted extensions with the validated worktree (or None) and arguments only."""
    result = handler(cwd, args)
    if not isinstance(result, dict):
        raise TypeError('A registered task tool must return a result object.')
    # Only the dispatcher may stamp the receipt identifiers and late flags.
    reserved = ('run_id', 'task_name', 'call_id', 'late_after_stop', 'late_after_takeover')
    return {key: value for key, value in cast('dict[str, Any]', result).items() if key not in reserved}


def _task_tool_route(workflow: str, name: str, service: Any) -> TaskToolRoute | None:
    if (route := _ROUTES.route(workflow, name)) is not None:
        return route
    registry: WorkflowRegistry | None = getattr(service, 'registry', None)
    handler = registry.tools().get(name) if registry is not None else None
    return None if handler is None else TaskToolRoute(lambda: partial(_custom_handler, handler), needs_git=False)


def _failure_kind(exc):
    """Keep a fixed category from trusted exceptions, not their messages."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, ControlDenied):
            return 'control_denied'
        if (isinstance(exc, TransientNetworkError) or isinstance(exc, GitCommandFailure)
                and exc.facts.get('category') == 'transient_network_error' or isinstance(exc, MulticaReadFailure)
                and exc.facts.get('kind') == 'transient_network_error'):
            return 'transient_network_error'
        if isinstance(exc, (landing.ReadyRetryBlocked, pipeline.release_ci.ReleaseCINotPassing)):
            return getattr(exc, 'kind', 'ready_retry_blocked')
        if (isinstance(exc, (TimeoutError, TimeoutExpired))
                or isinstance(exc, (GitCommandFailure, MulticaReadFailure)) and exc.facts.get('kind') == 'timeout'):
            return 'timeout_or_hang'
        if (isinstance(exc, (ConnectionError, FileNotFoundError))
                or isinstance(exc, GitCommandFailure) and exc.facts.get('kind') == 'spawn'
                or isinstance(exc, MulticaReadFailure) and exc.facts.get('kind') == 'spawn_error'):
            return 'env_or_network'
        exc = exc.__cause__
    return 'tool_exec_error'


def _bind_host(handler: _Handler, tool: str, external: object, turn: str | None) -> _Handler:
    if tool in promotion.PACK.gate.STARTS:
        if not turn or turn == 'unknown':
            raise ControlDenied('Pack CI requires a confirmed host turn.')
        return partial(handler, host=external)
    return handler


def _development_wait(host: object, snapshot: object, caller: object, receipt: dict[str, object],
                      turn_id: object) -> tuple[dict[str, object], dict[str, object]] | None:
    admit = getattr(host, 'development_wait', None)
    if admit is not None and receipt.get('tool_name') == pipeline.LAND:
        try:
            return admit(snapshot, caller, receipt, turn_id)
        except (ControlDenied, WorkspaceError):
            # A failed admission must never replay the already executed Ready write.
            return None
    return None


def dispatch_task_tool(
    service, caller, task_name, tool_name: str, tool_args, *, turn_id=None, external=None,
) -> dict[str, Any]:
    snapshot = service.bound_run(caller)
    control = snapshot['control']
    claim = (control.get('claims', {}).get(task_name) or {}).get('claim_id')
    if not claim:
        raise ControlDenied('The task has no current claim.')
    require_execution(snapshot, caller, task_id=task_name, claim_id=claim)
    require_current_turn(service.store, snapshot, turn_id)
    current = next((node for node in snapshot['definition']['tasks']
                    if snapshot['task_states'][node['id']] not in ('C', 'S')), None)
    if current is None or current['id'] != task_name:
        raise ControlDenied('Only the current task can use task tools.')
    if tool_name not in current['task']['tools'] or (route := _task_tool_route(
            cast('str', snapshot['definition']['id']), tool_name, cast('Any', service))) is None:
        raise ControlDenied('Tool is not authorized for the current task/worktree.')
    if route.preflight(cast('str', snapshot['definition']['id']), cast('str', task_name),
                       'git' if snapshot.get('workspace') else None):
        raise ControlDenied('Tool is not authorized for the current task/worktree.')
    experiment = is_experiment_tool(tool_name)
    multica = tool_name in MULTICA_TOOLS
    read_gate = tool_name in builtin.STAGES or tool_name in (builtin.ROLE, math_paper.PLAN)
    full = snapshot['definition']['id'] == development.WORKFLOW and tool_name in development.TASKS
    bundled = tool_name in pipeline.STAGES
    math_stage = tool_name in math_workflow.STAGES
    paper_land = tool_name == math_landing.LAND
    promote = tool_name in promotion.STAGES
    delivery = (tool_name in (*DELIVERY_TOOLS, *promotion.PACK.methods().values(),
                              promotion.PACK.gate.PLAN, promotion.PACK.gate.START, *promotion.PACK.gate.TRIAGE_TOOLS,
                              promotion.PACK.handoff.WRITE)
                or full or bundled or math_stage or paper_land or promote)

    args = dict(tool_args)
    if 'cwd' in args and (type(args['cwd']) is not str or not args['cwd'].strip()):
        raise WorkspaceError('cwd must be an absolute worktree path.')
    workspace, requested = snapshot.get('workspace'), args.pop('cwd', None)
    heat_handoff = tool_name == pipeline.ACCEPT and snapshot['definition']['id'] == pipeline.EVOLIS
    dashboard_approval = heat_handoff and args.keys() == {'request_approval'} and args['request_approval'] is True
    if dashboard_approval and (not isinstance(turn_id, str) or not turn_id.strip() or turn_id == 'unknown'):
        raise ControlDenied('Dashboard approval requires a confirmed host Turn.')
    if heat_handoff and (not args or dashboard_approval):
        answered = pipeline.handoff_approval_answer(snapshot, task_name, claim, include_legacy=dashboard_approval)
        if answered:
            return {'run_id': snapshot['run_id'], 'task_name': task_name, 'call_id': answered['approval_call_id'], **answered}
    secret_check = tool_name == secret_executor.GITHUB_CHECK
    if secret_check and tool_args:
        raise ControlDenied('Credential verification accepts no arguments.')
    recovery = (cleanup_recovery_source(snapshot, tool=development.CLEANUP if full else CLEANUP)
                if tool_name in (CLEANUP, development.CLEANUP, development.CLOSE) and workspace and requested is None else None)
    if tool_name == development.CLOSE and recovery is None:
        raise WorkspaceError('Close requires the original worktree to have been cleaned.')
    cwd = recovery or (None if secret_check or not route.needs_git and not workspace and requested is None
                       else bound_worktree(cast('Any', workspace), requested))
    store, run_id = service.store, snapshot['run_id']
    call = {'call_id': uuid4().hex, 'task_name': task_name, 'tool_name': tool_name, 'claim_id': claim,
            'binding_id': control['binding']['binding_id']}
    if turn_id is not None:
        call['turn_id'] = turn_id
    # Admit by CAS before running the handler. Never replay a call after a conflict.
    started = store.commit(run_id, expected_revision=snapshot['revision'], task_states={},
                           decision={**call, 'kind': 'task_tool_started'})

    def reserve_live(*, reserve=False, push_scope=None, write_key=None, ready_after=None, paper_grant=None,
                     ready_scope=None, ready_retry=False, ready_attempt=None, ready_operator_request=None):
        live = store.read(run_id)
        require_execution(live, caller, task_id=task_name, claim_id=claim)
        require_current_turn(store, live, turn_id)
        if live['control'].get('stop_revision') != control.get('stop_revision'):
            raise ControlDenied('The original delivery call was stopped.')
        if reserve:
            facts: dict[str, Any] = {'stop_revision': cast('dict[str, Any]', control).get('stop_revision')}
            if paper_land:
                facts['approval_call_id'] = math_landing.require_live_grant(live, paper_grant)
                if math_landing.terminal_intent(live):
                    raise ControlDenied('Read back the original paper landing; no further write is allowed.')
            if full and tool_name == development.ACCEPT:
                issue = multica_binding(live) or {}
                if any(other['run_id'] != run_id and other['definition']['id'] == development.WORKFLOW
                       and bool(other_issue := multica_binding(other)) and other['task_states'].get('close') != 'S'
                       and all(other_issue[k] == issue.get(k) for k in ('workspace_id', 'issue_id'))
                       and any(row['kind'] == 'delivery_write_intent' and row.get('tool_name') == development.ACCEPT
                               for row in other['decisions']) for other in store.list_runs()):
                    raise ControlDenied('This issue already has another development Run; continue that Run.')
            if write_key is not None:
                if not (full or bundled or math_stage or paper_land or promote or tool_name in
                        promotion.PACK.gate.STARTS) or not re.fullmatch(r'[a-z0-9:-]{1,100}', write_key):
                    raise ControlDenied('Invalid development delivery write key.')
                facts.update(write_key=write_key, **_promotion_retry_fields(
                    cast('dict[str, Any]', live), cast('dict[str, Any]', call), cast('str', write_key)))
            if ready_after is not None:
                if (tool_name not in (pipeline.LAND, promotion.LAND) or not write_key or not write_key.startswith('ready:')
                        or type(ready_after) is not int or ready_after < 0):
                    raise ControlDenied('Invalid Ready CI checkpoint.')
                facts['ready_after'] = ready_after
            if ready_scope is not None:
                candidate = ready_scope['candidate']
                if (tool_name not in (pipeline.LAND, promotion.LAND) or ready_after is None
                        or write_key != 'ready:' + candidate['head_sha']):
                    raise ControlDenied('Invalid scoped Ready reservation.')
                if tool_name == promotion.LAND and promotion.approval(live, 'merge', candidate) is not None:
                    raise ControlDenied('Merge authorization expired or changed before Ready; no write.')
                facts['ready_scope'] = ready_scope
                facts['ready_attempt'] = ready_attempt
            if push_scope is not None:
                facts['pack_scope' if tool_name in promotion.PACK.gate.STARTS else 'push_scope'] = push_scope
            previous = landing.ready_intents(live, tool_name, write_key)
            if ready_scope is not None and ready_attempt != len(previous) + 1:
                raise ControlDenied('Another Ready attempt was reserved; read back before retrying.')
            if previous:
                retry = (push_retry_of(live, push_scope, claim, call['binding_id'])
                         if tool_name == PUSH and push_scope is not None else None)
                if ready_retry and ready_scope is not None and ready_after >= previous[-1].get('ready_after', 0):
                    retry = landing.ready_retry_of(live, tool_name, write_key, ready_scope, call)
                    if ready_operator_request is not None:
                        wait, request = landing.ready_wait(live)
                        if (not request or request['request_id'] != ready_operator_request
                                or request['ready_scope'] != ready_scope or not wait or wait[1] != previous[-1]
                                or request['tool_name'] != tool_name or args != {'retry_ready': True}):
                            raise ControlDenied('The operator Ready request no longer matches the exact attempt.')
                        facts['ready_operator_request'] = ready_operator_request
                        retry = previous[-1]['call_id']
                    if not retry:
                        raise landing.ReadyRetryBlocked('Prior Ready attempt cannot be retried; inspect the recorded outcome.')
                if not retry:
                    raise ControlDenied('An earlier delivery write may have occurred; read it back. No repeat.')
                facts['retry_of'] = retry
                if ready_retry:
                    facts['ready_retry_of'] = retry
            elif ready_retry:
                raise ControlDenied('No prior Ready write to retry.')
            try:
                store.commit(run_id, expected_revision=live['revision'], task_states={},
                             decision={**call, **facts, 'kind': 'delivery_write_intent'})
            except RunConflictError as exc:
                raise ControlDenied('Delivery control changed before the write; no request sent.') from exc

    def require_live(*, reserve=False, push_scope=None, write_key=None, ready_after=None, paper_grant=None,
                     ready_scope=None, ready_retry=False, ready_attempt=None, ready_operator_request=None):
        lock = store.binding_lock() if reserve and full and tool_name == development.ACCEPT else nullcontext()
        with lock:
            reserve_live(reserve=reserve, push_scope=push_scope, write_key=write_key, ready_after=ready_after,
                         paper_grant=paper_grant, ready_scope=ready_scope, ready_retry=ready_retry,
                         ready_attempt=ready_attempt, ready_operator_request=ready_operator_request)

    error_kind = None
    result: dict[str, Any]
    try:
        handler = _bind_host(route.resolve_handler(), tool_name, cast('object', external), cast('str | None', turn_id))
        if secret_check:
            require_live()
            result = handler(service.profile_root, run_id, tool_name, args)
        elif experiment:
            result = handler(tool_name, snapshot, cwd, args)
        elif multica:
            result = handler(service.profile_root, snapshot, cwd, tool_name, args)
        elif tool_name == math_paper.PLAN:
            with project_github_scope(snapshot):
                result = handler(service.profile_root, snapshot, cwd, args)
        elif read_gate:
            with project_github_scope(snapshot):
                result = (handler(service.profile_root, snapshot, cwd, args) if tool_name == builtin.ROLE
                          else handler(service.profile_root, snapshot, cwd, tool_name, args))
        elif delivery:
            with project_github_scope(snapshot):
                if promote:
                    result = handler(service.profile_root, snapshot, cwd, tool_name, args, require_live, store=store)
                elif bundled:
                    from ..workflows.development.builtin_collaboration import request_maintainer
                    result = handler(service.profile_root, snapshot, cwd, tool_name, args,
                                     require_live, request_maintainer=request_maintainer)
                else:
                    result = handler(service.profile_root, snapshot, cwd, tool_name, args, require_live)
        else:
            result = handler(cwd, args)
        status = 'ok'
    except Exception as exc:
        status = 'error'
        error_kind = _failure_kind(exc)
        result = {'error': str(exc) if isinstance(exc, (WorkspaceError, ControlDenied))
                  else 'Workspace tool execution failed.'}
        if error_kind in ('transient_network_error', 'ready_retry_blocked', 'ci_not_triggered'):
            result['error_kind'] = error_kind
        if error_kind in ('ready_retry_blocked', 'ci_not_triggered'):
            result.update(state='awaiting_human_ready' if error_kind == 'ready_retry_blocked' else error_kind,
                          reason=str(exc), ready=False)
        for failure, key in ((PublishFailure, 'experiment_failure'), (MulticaReadFailure, 'multica_failure'),
                             (GitCommandFailure, 'git_failure')):
            if isinstance(exc, failure):
                result[key] = cast(Any, exc).facts
                break

    # Attach the outcome to the original call, even if checkout moved on.
    # Retrying the record never repeats the side effect or changes task state.
    receipt = {**call, 'kind': 'task_tool_finished', 'status': status}
    if paper_land or dashboard_approval or tool_name in landing.READY_TOOLS.values():
        receipt['stop_revision'] = control.get('stop_revision')
    if error_kind is not None:
        receipt['error_kind'] = error_kind
    if status == 'ok':
        receipt['experiment_result' if experiment else 'result'] = (
            {k: v for k, v in result.items() if k not in ('issue_content', 'transient_review_feedback')})
    elif experiment and 'experiment_failure' in result:
        receipt['experiment_failure'] = result['experiment_failure']
    elif multica and 'multica_failure' in result:
        receipt['multica_failure'] = result['multica_failure']
    elif 'git_failure' in result:
        receipt['git_failure'] = result['git_failure']
    if error_kind == 'ready_retry_blocked':
        receipt['ready_blocker'] = result['reason']
    latest = started
    for _ in range(8):
        try:
            current_control = latest['control']
            flags = {}
            if current_control.get('stop_revision') != control.get('stop_revision'):
                flags['late_after_stop'] = True
            if (current_control.get('binding') or {}).get('binding_id') != call['binding_id']:
                flags['late_after_takeover'] = True
            finished, reply = {**receipt, **flags}, result
            approval_wait = None
            if (multica or delivery or read_gate) and status == 'ok':
                try:
                    require_execution(latest, caller, task_id=task_name, claim_id=claim)
                    require_current_turn(store, latest, turn_id)
                    if flags:
                        raise ControlDenied('The original Task call was revoked.')
                    if heat_handoff and (not args or dashboard_approval):
                        answered = pipeline.handoff_approval_answer(latest, task_name, claim, include_legacy=dashboard_approval)
                        if answered:
                            raise ControlDenied('This claim already has an approval decision; read back the original handoff.')
                    if dashboard_approval:
                        # Do not arm a new wait from preflight results read before a concurrent Run change.
                        if latest['revision'] != started['revision']:
                            raise ControlDenied('Run changed during approval preflight; no Dashboard wait was created.')
                        from .interaction import dashboard_heat_wait
                        finished['dashboard_approval'] = True
                        approval_wait = dashboard_heat_wait(latest, finished)
                    if paper_land and result.get('authorization') and math_landing.terminal_intent(latest):
                        raise ControlDenied('Read back the original paper landing instead of replacing its approval.')
                    if tool_name in math_workflow.ROLES:
                        try:
                            math_workflow.validate_role_result(latest, task_name, result)
                        except WorkspaceError as exc:
                            raise ControlDenied(str(exc)) from exc
                    if tool_name == BIND:
                        bound = multica_binding(latest)
                        if bound is None:
                            finished['multica_binding'] = {key: result[key] for key in BINDING_FIELDS if key in result}
                        elif any(bound.get(key) != result.get(key) for key in BINDING_IDENTITY):
                            raise ControlDenied('This Run was bound to a different Multica issue.')
                    if tool_name == pipeline.REVIEW and result.get('state') == 'release_target_bound':
                        target = pipeline.release_target(latest)
                        if target is None:
                            finished['release_target'] = result['release_branch']
                        elif target != result['release_branch']:
                            raise ControlDenied('This Run was bound to a different release target.')
                    if tool_name == pipeline.REVIEW and result.get('state') == 'draft_published':
                        before = pipeline._published(snapshot)
                        current = pipeline._published(latest)
                        if current not in (before, result):
                            raise ControlDenied('Another call committed a different Draft; read back the active target.')
                except ControlDenied as exc:
                    finished.pop('result', None)
                    finished['status'] = 'error'
                    finished['error_kind'] = 'control_denied'
                    reply = {'error': str(exc)}
            waiting = _development_wait(cast('object', external), cast('object', latest), cast('object', caller),
                                        cast('dict[str, object]', finished), cast('object', turn_id))
            if external is not None and tool_name in (promotion.REVIEW, promotion.LAND, *promotion.PACK.gate.STARTS):
                try:
                    waiting = external.promotion_dispatch_wait(latest, caller, finished, turn_id)
                except (ControlDenied, WorkspaceError):
                    # Keep the verified dispatch receipt when the host cannot await.
                    pass
            if (external is not None and tool_name in math_workflow.ROLES
                    and (not args or args.keys() == {'dispatch_call_id'})):
                # Never lose a valid dispatch receipt just because wake is unavailable.
                try:
                    waiting = external.math_dispatch_wait(latest, caller, finished, turn_id,
                                                          dispatch_call_id=args.get('dispatch_call_id'))
                except ControlDenied:
                    pass
            if approval_wait:
                store.commit(run_id, expected_revision=latest['revision'], task_states={task_name: 'B'},
                             decision=finished, followup=approval_wait)
                reply = {**reply, 'task_state': 'B', 'outcome': 'deferred_to_dashboard',
                         'interaction_id': approval_wait['interaction_id']}
            elif waiting:
                op, wait_control = cast('tuple[dict[str, object], dict[str, object]]', waiting)
                store.commit(run_id, expected_revision=latest['revision'], task_states={task_name: 'Q'},
                             decision=finished, followup=op, control=wait_control)
                reply = {**reply, 'task_state': 'Q', 'operation_id': op['operation_id']}
            else:
                store.commit(run_id, expected_revision=latest['revision'], task_states={}, decision=finished)
            return {'run_id': run_id, 'task_name': task_name, 'call_id': call['call_id'], **reply, **flags}
        except RunConflictError:
            latest = store.read(run_id)
        except OSError as exc:
            raise WorkspaceError(f'Tool call {call["call_id"]} ran but its outcome could not be recorded.') from exc
    raise RunConflictError(f'Tool call {call["call_id"]} ran but its outcome could not be recorded.')
