"""Authorize task tools at admission; late results are facts, not transitions."""

from uuid import uuid4

from .git_experiment import PUBLISH, READ, PublishFailure, execute, is_experiment_tool
from .multica_intake import FLOW, NODE, TOOL as INTAKE, read_issue
from .run_store import RunConflictError
from .session_binding import ControlDenied, require_current_turn, require_execution
from .workspace import WORKSPACE_TOOLS, WorkspaceError, bound_worktree


TASK_TOOL_REGISTRY = {**WORKSPACE_TOOLS, PUBLISH: execute, READ: execute, INTAKE: read_issue}


def _experiment_scope_error(workflow_id, task_name, tool_name):
    if is_experiment_tool(tool_name):
        required_task = 'A' if tool_name == PUBLISH else 'B'
        if workflow_id != 'github-experiment' or task_name != required_task:
            return f'仅可用于 github-experiment 的节点 {required_task}'
    return None


def preflight_task_tool(workflow_id, task_name, tool_name, workspace):
    """Check the static requirements of the task-tool route, not caller authority."""
    if tool_name in TASK_TOOL_REGISTRY:
        if workspace != 'git':
            return 'Workflow 缺少 workspace: git'
        if tool_name == INTAKE and (workflow_id, task_name) != (FLOW, NODE):
            return f'仅可用于 {FLOW} 的节点 {NODE}'
        return _experiment_scope_error(workflow_id, task_name, tool_name)
    return None  # Separately routed capabilities, e.g. Await, do not use a worktree.


def dispatch_task_tool(service, caller, task_name, tool_name, tool_args, *, turn_id=None):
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

    args = dict(tool_args)
    if 'cwd' in args and (type(args['cwd']) is not str or not args['cwd'].strip()):
        raise WorkspaceError('cwd must be an absolute worktree path.')
    cwd = bound_worktree(snapshot.get('workspace'), args.pop('cwd', None))
    store, run_id = service.store, snapshot['run_id']
    call = {'call_id': uuid4().hex, 'task_name': task_name, 'tool_name': tool_name, 'claim_id': claim,
            'binding_id': control['binding']['binding_id']}
    # Compare-and-swap is the admission point: no handler runs if the claim
    # or other persisted state changed after our read. Do not replay the call.
    started = store.commit(run_id, expected_revision=snapshot['revision'], task_states={},
                           decision={**call, 'kind': 'task_tool_started'})
    try:
        if experiment:
            result = execute(tool_name, snapshot, cwd, args)
        elif tool_name == INTAKE:
            result = read_issue(service.profile_root, cwd, args)
        else:
            result = WORKSPACE_TOOLS[tool_name](cwd, args)
        status = 'ok'
    except PublishFailure as exc:
        result, status = {'error': str(exc), 'experiment_failure': exc.facts}, 'error'
    except WorkspaceError as exc:
        result, status = {'error': str(exc)}, 'error'
    except Exception:
        result, status = {'error': 'Workspace tool execution failed.'}, 'error'

    # Attach the outcome to the original call, even if checkout moved on.
    # Retrying the record never repeats the side effect or changes task state.
    receipt = {**call, 'kind': 'task_tool_finished', 'status': status}
    if status == 'ok':
        receipt['experiment_result' if experiment else 'result'] = result
    elif experiment and 'experiment_failure' in result:
        receipt['experiment_failure'] = result['experiment_failure']
    latest = started
    for _ in range(8):
        try:
            current_control = latest['control']
            flags = {}
            if current_control.get('stop_revision') != control.get('stop_revision'):
                flags['late_after_stop'] = True
            if (current_control.get('binding') or {}).get('binding_id') != call['binding_id']:
                flags['late_after_takeover'] = True
            store.commit(run_id, expected_revision=latest['revision'], task_states={}, decision={**receipt, **flags})
            return {'run_id': run_id, 'task_name': task_name, 'call_id': call['call_id'], **result, **flags}
        except RunConflictError:
            latest = store.read(run_id)
        except OSError as exc:
            raise WorkspaceError(f'Tool call {call["call_id"]} ran but its outcome could not be recorded.') from exc
    raise RunConflictError(f'Tool call {call["call_id"]} ran but its outcome could not be recorded.')
