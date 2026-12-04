"""Authorize task tools at admission; late results are facts, not transitions."""

from contextlib import nullcontext
import re
from subprocess import TimeoutExpired
from uuid import uuid4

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
from .session_binding import ControlDenied, require_current_turn, require_execution
from ..connectors.git.workspace import GitCommandFailure, WORKSPACE_TOOLS, WorkspaceError, bound_worktree


TASK_TOOL_REGISTRY = {**WORKSPACE_TOOLS, PUBLISH: execute, READ: execute,
                      secret_executor.GITHUB_CHECK: secret_executor.execute,
                      **dict.fromkeys(MULTICA_TOOLS, execute_multica),
                      **dict.fromkeys(development.TOOLS, development.execute),
                      **dict.fromkeys(DELIVERY_TOOLS, execute_delivery),
                      **dict.fromkeys(builtin.STAGES, builtin.execute), builtin.ROLE: builtin.resolve_role,
                      **dict.fromkeys(pipeline.STAGES, pipeline.execute), math_paper.PLAN: math_paper.execute_plan,
                      **dict.fromkeys(math_workflow.STAGES, math_workflow.execute),
                      math_landing.LAND: math_landing.execute,
                      **dict.fromkeys(promotion.STAGES, promotion.execute)}


def _experiment_scope_error(workflow_id, task_name, tool_name):
    if is_experiment_tool(tool_name):
        required_task = 'A' if tool_name == PUBLISH else 'B'
        if workflow_id != 'github-experiment' or task_name != required_task:
            return f'仅可用于 github-experiment 的节点 {required_task}'
    return None


def preflight_task_tool(workflow_id, task_name, tool_name, workspace):
    """Check the static requirements of the task-tool route, not caller authority."""
    if tool_name in MULTICA_TOOLS or tool_name == secret_executor.GITHUB_CHECK:
        return None  # Frozen Task capabilities and Run binding scope the adapter.
    if tool_name in development.TOOLS or (workflow_id == development.WORKFLOW and tool_name in DELIVERY_TOOLS):
        if workflow_id != development.WORKFLOW or development.TASKS.get(tool_name) != task_name:
            return 'Tool is scoped to its development delivery Task.'
    if tool_name == builtin.ROLE:
        return None  # Reusable on any frozen Task, with a verified issue binding.
    if tool_name == math_paper.PLAN and (workflow_id != math_paper.WORKFLOW or task_name != 'plan'):
        return 'Tool is scoped to the math-paper plan Task.'
    if tool_name == math_landing.LAND and (workflow_id, task_name) != (math_paper.WORKFLOW, math_landing.TASK):
        return 'Tool is scoped to the protected math-paper landing Task.'
    if tool_name in math_workflow.STAGES and (workflow_id != math_paper.WORKFLOW
                                             or task_name != math_workflow.STAGES[tool_name]):
        return 'Tool is scoped to its math-paper stage.'
    if tool_name in promotion.STAGES and (workflow_id != promotion.WORKFLOW
                                         or task_name != promotion.STAGES[tool_name]):
        return 'Tool is scoped to its release promotion stage.'
    stages = {**builtin.STAGES, **pipeline.STAGES}
    if tool_name in stages and (workflow_id not in pipeline.WORKFLOWS or task_name != stages[tool_name]):
        return 'Tool is scoped to its bundled development stage.'
    if tool_name in TASK_TOOL_REGISTRY:
        if workspace != 'git':
            return 'Workflow 缺少 workspace: git'
        return _experiment_scope_error(workflow_id, task_name, tool_name)
    return None  # Separately routed capabilities, e.g. Await, do not use a worktree.


def _failure_kind(exc):
    """Keep a fixed category from trusted exceptions, not their messages."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, ControlDenied):
            return 'control_denied'
        if (isinstance(exc, TransientNetworkError) or isinstance(exc, GitCommandFailure)
                and exc.facts.get('category') in ('proxy_or_network', 'transient_network_error')):
            return 'transient_network_error'
        if isinstance(exc, landing.ReadyRetryBlocked):
            return 'ready_retry_blocked'
        if (isinstance(exc, (TimeoutError, TimeoutExpired))
                or isinstance(exc, (GitCommandFailure, MulticaReadFailure)) and exc.facts.get('kind') == 'timeout'):
            return 'timeout_or_hang'
        if (isinstance(exc, (ConnectionError, FileNotFoundError))
                or isinstance(exc, GitCommandFailure) and exc.facts.get('kind') == 'spawn'
                or isinstance(exc, MulticaReadFailure) and exc.facts.get('kind') == 'spawn_error'):
            return 'env_or_network'
        exc = exc.__cause__
    return 'tool_exec_error'


def dispatch_task_tool(service, caller, task_name, tool_name, tool_args, *, turn_id=None, external=None):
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
    if tool_name not in current['task']['tools'] or tool_name not in TASK_TOOL_REGISTRY:
        raise ControlDenied('Tool is not authorized for the current task/worktree.')
    if preflight_task_tool(snapshot['definition']['id'], task_name, tool_name,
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
    delivery = tool_name in DELIVERY_TOOLS or full or bundled or math_stage or paper_land or promote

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
    cwd = recovery or (None if secret_check or (multica or tool_name == builtin.ROLE) and not workspace and requested is None else bound_worktree(workspace, requested))
    store, run_id = service.store, snapshot['run_id']
    call = {'call_id': uuid4().hex, 'task_name': task_name, 'tool_name': tool_name, 'claim_id': claim,
            'binding_id': control['binding']['binding_id']}
    if turn_id is not None:
        call['turn_id'] = turn_id
    # Compare-and-swap is the admission point: no handler runs if the claim
    # or other persisted state changed after our read. Do not replay the call.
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
            facts = {'stop_revision': control.get('stop_revision')}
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
                if not (full or bundled or math_stage or paper_land or promote) or not re.fullmatch(r'[a-z0-9:-]{1,100}', write_key):
                    raise ControlDenied('Invalid development delivery write key.')
                facts['write_key'] = write_key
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
                facts['push_scope'] = push_scope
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
    result: dict
    try:
        if secret_check:
            require_live()
            result = secret_executor.execute(service.profile_root, run_id, tool_name, args)
        elif experiment:
            result = execute(tool_name, snapshot, cwd, args)
        elif multica:
            result = execute_multica(service.profile_root, snapshot, cwd, tool_name, args)
        elif tool_name == math_paper.PLAN:
            with project_github_scope(snapshot):
                result = math_paper.execute_plan(service.profile_root, snapshot, cwd, args)
        elif read_gate:
            with project_github_scope(snapshot):
                result = (builtin.resolve_role(service.profile_root, snapshot, cwd, args) if tool_name == builtin.ROLE
                          else builtin.execute(service.profile_root, snapshot, cwd, tool_name, args))
        elif delivery:
            with project_github_scope(snapshot):
                if promote:
                    result = promotion.execute(service.profile_root, snapshot, cwd, tool_name, args,
                                               require_live, store=store)
                elif bundled:
                    from ..workflows.development.builtin_collaboration import request_maintainer
                    result = pipeline.execute(service.profile_root, snapshot, cwd, tool_name, args,
                                              require_live, request_maintainer=request_maintainer)
                else:
                    handler = (math_landing.execute if paper_land else math_workflow.execute if math_stage
                               else development.execute if full else execute_delivery)
                    result = handler(service.profile_root, snapshot, cwd, tool_name, args, require_live)
        else:
            result = WORKSPACE_TOOLS[tool_name](cwd, args)
        status = 'ok'
    except Exception as exc:
        status = 'error'
        error_kind = _failure_kind(exc)
        result = {'error': str(exc) if isinstance(exc, (WorkspaceError, ControlDenied))
                  else 'Workspace tool execution failed.'}
        if error_kind in ('transient_network_error', 'ready_retry_blocked'):
            result['error_kind'] = error_kind
        if error_kind == 'ready_retry_blocked':
            result.update(state='awaiting_human_ready', reason=str(exc), ready=False)
        for failure, key in ((PublishFailure, 'experiment_failure'), (MulticaReadFailure, 'multica_failure'),
                             (GitCommandFailure, 'git_failure')):
            if isinstance(exc, failure):
                result[key] = exc.facts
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
            waiting = None
            if external is not None and tool_name == promotion.REVIEW:
                try:
                    waiting = external.promotion_dispatch_wait(latest, caller, finished, turn_id)
                except (ControlDenied, WorkspaceError):
                    # Keep the verified dispatch receipt when the host cannot await.
                    pass
            if external is not None and tool_name in math_workflow.ROLES and (not args or args.keys() == {'dispatch_call_id'}):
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
                op, wait_control = waiting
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
