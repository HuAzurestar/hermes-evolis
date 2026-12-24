"""Train command execution, loaded after parsing to keep help dependency-free."""

import argparse
import json
import sqlite3
import sys

from pydantic import RootModel, ValidationError

from evolis.contracts.dashboard_train import (
    AddDependency,
    AddRun,
    AttachRun,
    ConfigTrain,
    DispatchTrain,
    EjectTrain,
    PackTrain,
    Pause,
    PlanRun,
    ReconcileRollback,
    ReleaseDispatch,
    RemoveRun,
    ReplaceRun,
    Resume,
)
from evolis.contracts.train_fleet import FleetCommand, FleetView
from evolis.surfaces.train_board import TrainBoard
from evolis.surfaces.train_control import TrainControl
from evolis.workflows.merge_train.fleet import QueueChanged

__all__ = ['train_command']

_GRAPH_EDITS = {'add': AddRun, 'plan': PlanRun, 'attach': AttachRun, 'dep': AddDependency, 'remove': RemoveRun,
                'replace': ReplaceRun}


def _board(control, args):
    if args.target != 'develop':
        raise ValueError('Only develop supports the train board')
    board = TrainBoard(control.root)
    if args.train_operation == 'tail':
        return board.tail()
    if args.train_operation == 'selection':
        return board.selection(args.operation_id)
    if args.train_operation == 'operations':
        return board.operation(args.operation_id)
    return board.dag() if args.train_operation == 'dag' else board.assembly()


def _fleet(control, args):
    if args.fleet_action == 'apply':
        request = RootModel[FleetCommand].model_validate_json(args.command_json).root
        return control.control_fleet(request, actor='cli-operator')
    if args.fleet_action == 'sources':
        return TrainBoard.search_sources(control.root, project=args.project, issue=args.issue, keyword=args.keyword,
                                         cursor=args.cursor, limit=args.limit)
    view = TrainBoard.fleet(control.root, train_id=args.train_id, project=args.project, profile_id=args.profile_id)
    return FleetView.model_validate(view).model_dump(mode='json')


def _command(control, args: argparse.Namespace) -> dict:
    operation = args.train_operation
    if operation in {'dag', 'assembly', 'operations', 'selection', 'tail'}:
        return _board(control, args)
    if operation in {'graph', 'queue', 'plan', 'config'}:
        return control.read(operation)
    values = vars(args)
    if operation == 'graph-edit':
        payload = {name: values[name] for name in ('revision', 'run_id', 'priority', 'no_pack', 'after', 'replacement')
                   if name in values}
        model = _GRAPH_EDITS[args.graph_action]
        return control.graph(model.model_validate({**payload, 'action': args.graph_action}))
    if operation in {'pause', 'resume'}:
        payload = {'revision': args.revision, 'action': operation}
        if operation == 'pause':
            payload['reason'] = args.reason
        model = Pause if operation == 'pause' else Resume
        return control.pause(model.model_validate(payload))
    if operation == 'eject':
        return control.eject(EjectTrain(revision=args.revision, run_id=args.run_id, confirm=args.confirm))
    return _configure_or_dispatch(control, args)


def _configure_or_dispatch(control, args):
    if args.train_operation == 'pack':
        return control.pack(PackTrain(revision=args.revision, run_ids=args.run_ids))
    if args.train_operation == 'reconcile':
        return control.reconcile(args.run_id, args.revision, args.apply)
    if args.train_operation == 'rollback':
        return control.rollback(ReconcileRollback(revision=args.revision, pack_id=args.pack_id,
                                                  pull_request=args.pull_request, confirm=args.confirm))
    if args.train_operation == 'release':
        return control.release(ReleaseDispatch(revision=args.revision, pack_id=args.pack_id, confirm=args.confirm))
    if args.train_operation == 'dispatch':
        return control.dispatch(DispatchTrain(revision=args.revision, pack_id=args.pack_id))
    return control.config(ConfigTrain(revision=args.revision, max_pack_size=args.max_pack_size))


def train_command(args: argparse.Namespace, profile_root) -> int:
    root = profile_root(args, args.train_parser)
    try:
        control = TrainControl(root, args.target)
        result = _fleet(control, args) if args.train_operation == 'fleet' else _command(control, args)
    except (ValidationError, QueueChanged, OSError, ValueError, sqlite3.Error) as error:
        if isinstance(error, ValidationError):
            message = 'Invalid train arguments'
        elif isinstance(error, (OSError, sqlite3.Error)):
            message = 'Train storage or source is unavailable'
        else:
            message = str(error)
        if args.output == 'json':
            sys.stdout.write(json.dumps({'error': message}, ensure_ascii=False) + '\n')
        else:
            sys.stderr.write(f'evolis train: {message}\n')
        return 1
    indent = None if args.output == 'json' else 2
    sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=indent, sort_keys=True) + '\n')
    return 0
