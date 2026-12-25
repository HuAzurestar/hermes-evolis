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
from evolis.contracts.train_board import (
    AssemblyPreview,
    AssemblySelection,
    AssemblyTail,
    AssemblyView,
    DagEdit,
    DagView,
    TrainOperation,
)
from evolis.contracts.train_fleet import FleetCommand, FleetReceipt, FleetView
from evolis.contracts.train_sources import SourcePage
from evolis.surfaces.train_board import TrainBoard
from evolis.surfaces.train_control import TrainControl
from evolis.workflows.merge_train.dispatch import LandingBlocked
from evolis.workflows.merge_train.fleet import QueueChanged

from .access import APIError

__all__ = ['register_train_routes']


# Only stable, actionable codes may cross this boundary. Other conflicts
# can include provider details, repository paths or internal identifiers.
_SEARCH_LENGTH = 160
_PUBLIC_CONFLICTS = frozenset({
    'ambiguous_source_binding', 'conflicting_train_plans', 'fresh_single_assembly_required',
    'idempotency_conflict', 'invalid_transition', 'missing_or_duplicate_source',
    'promotion_definition_changed', 'promotion_not_ready', 'source_mismatch', 'source_unavailable',
    'stale_plan', 'stale_revision', 'stale_target', 'unverified_first_choice',
    'legacy_control_required', 'not_reservation_owner', 'pause_before_clearing_target', 'target_required',
    'target_reserved', 'train_not_ready', 'unknown_train',
})


def _conflict(exc: QueueChanged) -> APIError:
    code = str(exc)
    return APIError(409, public_message=code if code in _PUBLIC_CONFLICTS else None)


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
            raise _conflict(exc) from exc

    return run


def _board(view):
    def run(views, _dashboard, params):
        if params.get('target', 'develop') != 'develop':
            raise APIError(400)
        try:
            return _project_board(TrainBoard(views.queries.root), view, params)
        except QueueChanged as exc:
            raise _conflict(exc) from exc

    return run


def _project_board(board, view, params):
    if view == 'assembly-tail':
        return board.tail()
    if view == 'selection':
        return board.selection(params['operation_id'])
    if view == 'operation':
        return board.operation(params['operation_id'])
    return board.dag() if view == 'dag' else board.assembly()


def _apply(views, _dashboard, params, data):
    if not views.integrations_enabled:
        raise APIError(403)
    if params.get('target', 'develop') != 'develop':
        raise APIError(400)
    try:
        return TrainBoard(views.queries.root).apply(data, actor='dashboard-operator')
    except QueueChanged as exc:
        raise _conflict(exc) from exc


def _fleet(views, _dashboard, params):
    return TrainBoard.fleet(views.queries.root, **params)


def _sources(views, _dashboard, params):
    if not views.integrations_enabled:
        raise APIError(403)
    if any(len(params.get(k, '')) > _SEARCH_LENGTH for k in ('issue', 'keyword')):
        raise APIError(400)
    return TrainBoard.search_sources(views.queries.root, **params)


def _control_fleet(views, _dashboard, _params, data):
    if not views.integrations_enabled:
        raise APIError(403)
    try:
        return TrainControl(views.queries.root, 'develop').control_fleet(data, actor='dashboard-operator')
    except QueueChanged as exc:
        raise _conflict(exc) from exc


def register_train_routes(router, prefix, read, write):
    fleet = prefix + '/train/fleet'
    sources = prefix + '/train/sources'
    router.add_api_route(fleet, read(fleet, _fleet, FleetView), methods=['GET'], operation_id='getTrainFleet')
    router.add_api_route(fleet, write(fleet, _control_fleet, FleetCommand, FleetReceipt, 200),
                         methods=['POST'], operation_id='controlTrainFleet')
    router.add_api_route(sources, read(sources, _sources, SourcePage, operator=True),
                         methods=['GET'], operation_id='getTrainSources')
    for leaf, name, model in (
        ('dag', 'getTrainDag', DagView), ('assembly', 'getTrainAssembly', AssemblyView),
        ('operations/{operation_id}', 'getTrainOperation', TrainOperation),
        ('assembly-tail', 'getTrainAssemblyTail', AssemblyTail),
        ('assembly/{operation_id}', 'getTrainSelection', AssemblySelection),
    ):
        path = prefix + '/train/' + leaf
        handler = _board({TrainOperation: 'operation', AssemblySelection: 'selection'}.get(model, leaf))
        router.add_api_route(path, read(path, handler, model), methods=['GET'], operation_id=name)
    for leaf, name, payload in (
        ('dag', 'editTrainDag', DagEdit), ('assembly', 'previewTrainAssembly', AssemblyPreview),
    ):
        path = prefix + '/train/' + leaf
        endpoint = write(path, _apply, payload, TrainOperation, 200)
        router.add_api_route(path, endpoint, methods=['POST'], operation_id=name)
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
