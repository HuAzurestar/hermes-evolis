"""Offline Workflow, Run, Task and event queries and Run controls."""

import json
import sys
from importlib import import_module

__all__ = ["RUN_CONTROL", "execution_command", "offline_query", "run_parsers"]

_APPROVAL_CONTROL = ("approval-pending", "approval-respond")
RUN_CONTROL = ("stop", "resume", "takeover", "handoff", "budget-reset", "unblock", "abort-wait", "cancel",
               *_APPROVAL_CONTROL)


def _target_options(leaf, action):
    if action == "takeover":
        leaf.add_argument("--session-id", required=True, help="Target main Hermes Session ID")
    if action == "handoff":
        target = leaf.add_mutually_exclusive_group(required=True)
        target.add_argument("--session-id", help="Target main Hermes Session ID")
        target.add_argument("--new-session", action="store_true", help="Create a managed Gateway Session")
    if action == "approval-respond":
        leaf.add_argument("--request-id", required=True)
        leaf.add_argument("--authority-epoch", required=True, type=int)
        leaf.add_argument("--instance-id", required=True)
        leaf.add_argument("--choice", required=True, choices=("once", "session", "always", "deny"))


def run_parsers(commands, query_options, profile_options):
    for name, actions in (("workflow", ("list", "show")), ("run", ("list", "show", *RUN_CONTROL)), ("task", ("show",))):
        group = commands.add_parser(name, help=("Query or control Runs" if name == "run" else
                                                f"Query {name} records offline"))
        sub = group.add_subparsers(dest="query_action", required=True)
        for action in actions:
            leaf = sub.add_parser(action, parents=[query_options])
            profile_options(leaf, required=action in RUN_CONTROL)
            leaf.set_defaults(profile_parser=leaf)
            if action == "show" or action in RUN_CONTROL:
                leaf.add_argument("workflow_id" if name == "workflow" else "run_id")
                if name == "task" or action in ("unblock", "abort-wait"):
                    leaf.add_argument("task_name")
            _target_options(leaf, action)
            if action == "abort-wait":
                leaf.description = "Abort a local Q wait; does not cancel the child or provider operation."
                leaf.add_argument("--operation-id", required=True, help="Exact active wait operation ID")
                leaf.add_argument("--reason", required=True,
                                  help="Short reason recorded in the Run timeline; do not include secrets")
            if action == "cancel":
                leaf.description = ("Permanently cancel local Run execution; "
                                    "does not interrupt live tools or cancel remote work.")
                leaf.add_argument("--reason", help="Short reason recorded in the Run timeline; do not include secrets")
                leaf.add_argument("--prune-worktree", action="store_true",
                                  help="Try to remove the clean Run worktree; first stop any external writers")
            if action in ("takeover", "handoff", "budget-reset", "unblock", "abort-wait", *_APPROVAL_CONTROL):
                leaf.add_argument("--expected-revision", required=True, type=int,
                                  help="Run revision read before changing it")
    events = commands.add_parser("events", parents=[query_options], help="Read the committed Run timeline")
    profile_options(events)
    events.set_defaults(profile_parser=events)
    events.add_argument("run_id")
    events.add_argument("--task", dest="task_name", help="Filter by exact Task name")


def offline_query(args, on_missing):
    try:
        query = import_module("evolis.core.query")
        workflow = import_module("evolis.core.workflow")
        bridge = import_module("evolis.adapters.hermes.gateway_bridge")
    except ModuleNotFoundError as exc:
        return on_missing(exc)

    queries = query.Queries(args.profile_root, gateway=bridge.GatewayBridge(args.profile_root.resolve()))
    action = getattr(args, "query_action", "")
    name = (args.command + " " + action).strip()
    method = name.replace(" ", "_")
    parameters = [getattr(args, key) for key in ("workflow_id", "run_id", "task_name") if hasattr(args, key)]
    legacy = method == "run_show" and not args.json
    try:
        result = getattr(queries, "run_snapshot" if legacy else method)(*parameters)
    except (query.QueryNotFound, workflow.WorkflowNotFoundError) as exc:
        sys.stderr.write(f"evolis {name}: {exc}\n")
        return 1 if legacy else 3
    except workflow.WorkflowLoadError as exc:
        sys.stderr.write(f"evolis {name}: invalid workflow definition: {exc}\n")
        return 1
    except (OSError, ValueError, KeyError, TypeError) as exc:
        sys.stderr.write(f"evolis {name}: could not read records: {exc}\n")
        return 1
    sys.stdout.write(json.dumps(result, indent=None if args.json else 2) + "\n")
    return 0


def _gateway_control(args, store):
    if args.query_action == 'handoff':
        actions = import_module("evolis.surfaces.dashboard_api.run_actions")
        return actions.gateway_handoff(args.profile_root.resolve(), args.run_id, args.session_id,
                                       expected_revision=args.expected_revision)
    if args.query_action == 'budget-reset':
        budget = import_module("evolis.core.work_budget")
        return budget.reset_budget(store, args.run_id, expected_revision=args.expected_revision)
    actions = import_module("evolis.surfaces.dashboard_api.run_actions")
    response = ({key: getattr(args, key) for key in ('request_id', 'authority_epoch', 'instance_id', 'choice')}
                if args.query_action == 'approval-respond' else None)
    return actions.host_approval_action(store, args.profile_root.resolve(), args.run_id,
                                        expected_revision=args.expected_revision, response=response)


def execution_command(args, on_missing):
    action = args.query_action
    try:
        runs = import_module("evolis.core.run_store")

        if action == 'cancel':
            cancel = import_module("evolis.train.cancellation")
            result = cancel.cancel_run(args.profile_root, args.run_id, reason=args.reason,
                                       prune_worktree=args.prune_worktree)
        elif action == 'takeover':
            binding = import_module("evolis.core.session_binding")
            result = binding.SessionBinding(args.profile_root).takeover(
                args.run_id, args.session_id, expected_revision=args.expected_revision)
        elif action in ('handoff', 'budget-reset', *_APPROVAL_CONTROL):
            result = _gateway_control(args, runs.RunStore(args.profile_root))
        elif action == 'unblock':
            result = runs.RunStore(args.profile_root).unblock(args.run_id, args.task_name,
                                                              expected_revision=args.expected_revision)
        elif action == 'abort-wait':
            result = runs.RunStore(args.profile_root).abort_wait(
                args.run_id, args.task_name, args.operation_id, expected_revision=args.expected_revision,
                reason=args.reason)
        else:
            store = runs.RunStore(args.profile_root)
            with store.binding_lock():
                result = store.set_execution(args.run_id, allowed=action == 'resume')
    except ModuleNotFoundError as exc:
        return on_missing(exc)
    except FileNotFoundError as exc:
        sys.stderr.write(f"evolis run {action}: {exc}\n")
        return 3
    except (OSError, ValueError, KeyError, TypeError) as exc:
        sys.stderr.write(f"evolis run {action}: {exc}\n")
        return 1
    sys.stdout.write(json.dumps(result, indent=None if args.json else 2) + "\n")
    return _command_status(action, result)


def _command_status(action, result):
    if action in _APPROVAL_CONTROL:
        return 0 if result.get('status') == ('ready' if action == 'approval-pending' else 'resolved') else 1
    return 0
