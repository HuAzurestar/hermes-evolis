"""Train HTTP bindings; mutation authority stays with the Dashboard boundary."""

from evolis.contracts.dashboard_train import (
    ConfigTrain,
    DispatchReceipt,
    DispatchTrain,
    EjectTrain,
    GraphEdit,
    PackReceipt,
    PackTrain,
    PauseTrain,
    ReconcileRollback,
    ReleaseDispatch,
    ReleaseReceipt,
    RollbackReceipt,
    TrainConfig,
    TrainGraph,
    TrainPlan,
)
from evolis.surfaces.train_control import TrainControl
from evolis.workflows.merge_train.dispatch import LandingBlocked
from evolis.workflows.merge_train.fleet import QueueChanged

from .access import APIError

__all__ = ['register_train_routes']


def _read(view):
    def run(views, _dashboard, params):
        return TrainControl(views.queries.root, params['target']).read(view)

    return run


def _write(action):
    def run(views, _dashboard, params, data):
        if not views.integrations_enabled:
            raise APIError(403)
        control = TrainControl(views.queries.root, params['target'])
        try:
            return getattr(control, action)(data)
        except LandingBlocked as exc:
            raise APIError(409, public_message=str(exc)) from exc
        except QueueChanged as exc:
            raise APIError(409) from exc

    return run


def register_train_routes(router, prefix, read, write):
    for leaf, name, model in (
        ('graph', 'getTrainGraph', TrainGraph), ('queue', 'getTrainQueue', TrainPlan),
        ('plan', 'getTrainPlan', TrainPlan), ('config', 'getTrainConfig', TrainConfig),
    ):
        path = prefix + '/train/' + leaf
        router.add_api_route(path, read(path, _read(leaf), model), methods=['GET'], operation_id=name)
    for leaf, name, payload, model in (
        ('graph', 'editTrainGraph', GraphEdit, TrainGraph), ('pause', 'setTrainPause', PauseTrain, TrainConfig),
        ('eject', 'ejectTrainRun', EjectTrain, TrainPlan), ('config', 'setTrainConfig', ConfigTrain, TrainConfig),
        ('pack', 'prepareTrainPack', PackTrain, PackReceipt),
        ('dispatch', 'dispatchTrainPack', DispatchTrain, DispatchReceipt),
        ('release', 'releaseTrainDispatch', ReleaseDispatch, ReleaseReceipt),
        ('rollback', 'reconcileTrainRollback', ReconcileRollback, RollbackReceipt),
    ):
        path = prefix + '/train/' + leaf
        router.add_api_route(path, write(path, _write(leaf), payload, model, 200), methods=['POST'], operation_id=name)
