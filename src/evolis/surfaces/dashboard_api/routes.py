"""FastAPI bindings for the frozen v1 operation set."""

import sqlite3
from collections.abc import Callable
from http import HTTPStatus
from typing import Any

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import TypeAdapter, ValidationError
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse, Response

from evolis.contracts import dashboard as wire
from evolis.contracts import dashboard_mutations as mutations
from evolis.contracts.dashboard_assets import (
    AssetInventory,
    AssetPlan,
    AssetPlanReceipt,
    AssetPlanRequest,
    DefinitionDetail,
    WorkflowConfiguration,
)
from evolis.contracts.dashboard_disclosure import BLOB_CONTENT_PATH, BlobPreview, MilestonePage, RunDisclosureSummary
from evolis.contracts.dashboard_extensions import ExtensionInventory
from evolis.contracts.dashboard_integrations import (
    IntegrationConfiguration,
    IntegrationProviders,
    IntegrationStatus,
    MulticaAgents,
    MulticaConnectionRequest,
    MulticaConnectionTest,
    MulticaWorkspaceRequest,
    MulticaWorkspaces,
)
from evolis.contracts.dashboard_projects import (
    ProjectEdit,
    ProjectEditor,
    ProjectEditReceipt,
    ProjectList,
    ProjectResourceRequest,
    ProjectResources,
)
from evolis.contracts.dashboard_rollups import (
    DAILY_MEDIA,
    HOTSPOT_MEDIA,
    RUN_LITE_MEDIA,
    DailyInsights,
    HotspotRuns,
    RunLitePage,
)
from evolis.contracts.dashboard_rsi import BenchmarkPreview, FeedbackHistory, FeedbackReceipt, FeedbackRequest
from evolis.contracts.dashboard_updates import ReleaseNotice, UpdateCheckRequest, UpdateInstallRequest, UpdateStatus
from evolis.core.query import QueryNotFound
from evolis.core.run_store import RunConflictError
from evolis.surfaces.dashboard.dashboard_rsi import benchmark, feedback_history, record_feedback

from . import actions, reads, run_actions
from .access import APIError, authorize, error_response, profile_views
from .blobs import download
from .gateway_routes import register_gateway_routes
from .read_assets import (
    apply_upgrade,
    get_definition,
    get_workflow_configuration,
    list_assets,
    preview_upgrade,
    save_workflow_configuration,
)
from .read_disclosure import get_blob_preview, get_run_milestones, get_run_summary
from .read_extensions import get_extensions
from .read_integrations import (
    check_multica_connection,
    discover_multica_agents,
    discover_multica_workspaces,
    get_integration_providers,
    get_integrations,
)
from .read_integrations import get_configuration as get_integration_configuration
from .read_integrations import save_configuration as save_integration_configuration
from .read_profiles import list_profiles
from .read_projects import edit_project, get_project_editor, list_projects, resolve_project_resources
from .read_system import SystemReading, read_system
from .read_tasks import evidence_preview, get_task
from .release_status import check_updates, get_updates, install_update
from .stream import invalidation_stream
from .train_routes import register_train_routes
from .validation import read_body, read_parameters

__all__ = ['router']

_PREFIX = '/api/v1/profiles/{profile}'
router = APIRouter()
_VARIANTS = {
    wire.RunPage: ((RunLitePage, RUN_LITE_MEDIA),),
    wire.HealthInsights: ((DailyInsights, DAILY_MEDIA), (HotspotRuns, HOTSPOT_MEDIA)),
}


def _read_endpoint(path: str, handler: Callable, model: type[wire.WireModel] | None, *, operator: bool = False,
                   use_app_state: bool = False):
    async def endpoint(request: Request) -> Response:
        state = request.app.state
        dashboard = state.dashboard
        try:
            authorize(request, dashboard, write=False, operator=operator)
            params = read_parameters(request, path, 'get')
            profile = params.pop('profile', None)
            views = None if profile is None else await run_in_threadpool(profile_views, dashboard, profile, write=False)
            if model is None:
                return await invalidation_stream(views, dashboard, state.stream_shutdown)
            result = await run_in_threadpool(handler, views, state if use_app_state else dashboard, params)
        except (APIError, ValueError, QueryNotFound, OSError, sqlite3.Error) as error:
            return _failure(error)
        return _read_result(model, result)

    return endpoint


def _read_result(model, result):
    if isinstance(result, SystemReading):
        response = _json_result(model, result.panel)
        if response.status_code == HTTPStatus.OK:
            response.headers.update(result.headers())
        return response
    for variant, media in _VARIANTS.get(model, ()):
        if isinstance(result, variant):
            response = _json_result(variant, result)
            if response.status_code == HTTPStatus.OK:
                response.headers['Content-Type'] = media
            return response
    return _json_result(model, result)


def _failure(error: Exception) -> JSONResponse:
    if isinstance(error, APIError):
        return error_response(error.status, public_message=error.public_message)
    if isinstance(error, (QueryNotFound, FileNotFoundError)):
        return error_response(404)
    if isinstance(error, RunConflictError):
        return error_response(409)
    if isinstance(error, (ValueError, ClientDisconnect)):
        return error_response(400)
    return error_response(503)


def _json_result(model: type[wire.WireModel], result: Any, status: int = 200) -> JSONResponse:
    try:
        data = model.model_validate(result).model_dump(mode='json')
    except ValidationError:
        # Invalid stored data is not a client validation failure. Never include it in the reply.
        return error_response(500)
    return JSONResponse(data, status_code=status)


def _benchmark(views, run_id, params):
    if not views.integrations_enabled:
        raise APIError(403)
    return BenchmarkPreview(artifact=benchmark(views.queries.root, run_id, **params))


def _feedback_history(views, run_id, params):
    if not views.integrations_enabled:
        raise APIError(403)
    return {'entries': feedback_history(views.queries.root, run_id, **params)}


def _feedback(views, _dashboard, params, data: FeedbackRequest) -> FeedbackReceipt:
    if not views.integrations_enabled:
        raise APIError(403)
    event_id = record_feedback(views.queries.root, params['run_id'], label=data.label, note=data.note, task=data.task)
    return FeedbackReceipt(event_id=event_id)


def _answer(views, _dashboard, params, data):
    return actions.answer(views, params['run_id'], params['interaction_id'], data)


def _restart(views, _dashboard, _params, data):
    return actions.restart(views, data)


def _write_endpoint(path: str, handler: Callable, body: Any, model: type[wire.WireModel], status: int):
    adapter = TypeAdapter(body)

    async def endpoint(request: Request) -> Response:
        dashboard = request.app.state.dashboard
        try:
            authorize(request, dashboard, write=True)
            params = read_parameters(request, path, 'post')
            views = await run_in_threadpool(profile_views, dashboard, params.pop('profile'), write=True)
            payload = await read_body(request, adapter)
            result = await run_in_threadpool(handler, views, dashboard, params, payload)
        except (APIError, ValueError, QueryNotFound, RunConflictError, OSError, sqlite3.Error,
                ClientDisconnect) as error:
            return _failure(error)
        return _json_result(model, result, status)

    return endpoint


def _for_run(handler: Callable) -> Callable:
    def project(views, _state, params):
        return handler(views, params.pop('run_id'), params)

    return project


register_gateway_routes(router, _PREFIX, _read_endpoint)
register_train_routes(router, _PREFIX, _read_endpoint, _write_endpoint)

for _path, _operation, _handler, _model in (

    ('/runs/{run_id}/rsi/benchmark', 'getBenchmark', _for_run(_benchmark), BenchmarkPreview),
    ('/assets', 'listAssets', list_assets, AssetInventory),
    ('/assets/{kind}/{name}', 'getAssetDefinition', get_definition, DefinitionDetail),
    ('/updates', 'getUpdates', get_updates, UpdateStatus),
    ('/integrations', 'getIntegrations', get_integrations, IntegrationStatus),
    ('/integrations/providers', 'getIntegrationProviders', get_integration_providers, IntegrationProviders),
    ('/projects', 'listProjects', list_projects, ProjectList),
    ('/runs', 'listRuns', lambda views, _dashboard, params: reads.list_runs(views, params), wire.RunPage),

    ('/runs/{run_id}', 'getRun', _for_run(reads.get_run), wire.RunDetail),
    ('/runs/{run_id}/summary', 'getRunSummary', _for_run(get_run_summary), RunDisclosureSummary),
    ('/runs/{run_id}/milestones', 'getRunMilestones', _for_run(get_run_milestones), MilestonePage),
    ('/runs/{run_id}/blobs/{blob_id}/preview', 'getRunBlobPreview', _for_run(get_blob_preview), BlobPreview),

    ('/runs/{run_id}/tasks/{task_name}', 'getRunTask', _for_run(get_task), wire.RunTask),
    ('/runs/{run_id}/tasks/{task_name}/evidence', 'getEvidencePreview', _for_run(evidence_preview),
     wire.EvidencePreview),
    ('/runs/{run_id}/trajectory/tree', 'getTrajectoryTree', _for_run(reads.trajectory_tree), wire.TrajectoryTreePage),
    ('/runs/{run_id}/trajectory/events', 'listTrajectoryEvents', _for_run(reads.trajectory_events),
     wire.TrajectoryEventPage),
    ('/insights', 'getInsights', lambda views, board, params: reads.insights(views, params, pricing=board.pricing),
     wire.HealthInsights),
    ('/system', 'getSystem', lambda views, dashboard, _params: read_system(views, dashboard), wire.SystemPanel),
    ('/events', 'subscribeInvalidations', invalidation_stream, None),
):
    router.add_api_route(_PREFIX + _path, _read_endpoint(_PREFIX + _path, _handler, _model), methods=['GET'],
                         operation_id=_operation)

router.add_api_route(BLOB_CONTENT_PATH, download, methods=['GET'], operation_id='openRunBlob')
_extensions = _PREFIX + '/extensions'
router.add_api_route(_extensions, _read_endpoint(_extensions, get_extensions, ExtensionInventory, operator=True),
                     methods=['GET'], operation_id='getExtensions')
for _suffix, _diagnostic, _input, _output, _name in (
    ('test', check_multica_connection, MulticaConnectionRequest, MulticaConnectionTest, 'testMulticaConnection'),
    ('workspaces', discover_multica_workspaces, MulticaConnectionRequest, MulticaWorkspaces,
     'discoverMulticaWorkspaces'),
    ('agents', discover_multica_agents, MulticaWorkspaceRequest, MulticaAgents, 'discoverMulticaAgents'),
):
    _diagnostic_path = _PREFIX + '/integrations/multica/' + _suffix
    router.add_api_route(_diagnostic_path, _write_endpoint(_diagnostic_path, _diagnostic, _input, _output, 200),
                         methods=['POST'], operation_id=_name)

router.add_api_route('/api/v1/profiles', _read_endpoint('/api/v1/profiles', list_profiles, wire.ProfileList),
                     methods=['GET'], operation_id='listProfiles')
_notice_path = _PREFIX + '/release-notice'
router.add_api_route(
    _notice_path, _read_endpoint(_notice_path, lambda _views, state, _params: state.release_notice.read(),
                                ReleaseNotice, use_app_state=True),
    methods=['GET'], operation_id='getReleaseNotice',
)

_action_options = _PREFIX + '/runs/{run_id}/actions'
for _suffix, _name, _handler, _body, _result in (
    ('inspect', 'inspectHostApprovals', run_actions.approval_pending, mutations.RunRevisionRequest,
     mutations.HostApprovalList),
    ('respond', 'respondHostApproval', run_actions.approval_respond, mutations.HostApprovalRequest,
     mutations.HostApprovalResult),
):
    _host_path = f'{_PREFIX}/runs/{{run_id}}/host-approvals/{_suffix}'
    router.add_api_route(_host_path, _write_endpoint(_host_path, _handler, _body, _result, 200),
                         methods=['POST'], operation_id=_name)
_project_editor = _PREFIX + '/projects/editor'
router.add_api_route(_project_editor, _read_endpoint(_project_editor, get_project_editor, ProjectEditor, operator=True),
                     methods=['GET'], operation_id='getProjectEditor')
router.add_api_route(
    _project_editor, _write_endpoint(_project_editor, edit_project, ProjectEdit, ProjectEditReceipt, 200),
    methods=['POST'], operation_id='editProject',
)
_project_resources = _PREFIX + '/projects/resources'
router.add_api_route(
    _project_resources,
    _write_endpoint(_project_resources, resolve_project_resources, ProjectResourceRequest, ProjectResources, 200),
    methods=['POST'], operation_id='projectResources',
)
_asset_upgrade = _PREFIX + '/assets/workflow/{name}/upgrade'
router.add_api_route(_asset_upgrade, _read_endpoint(_asset_upgrade, preview_upgrade, AssetPlan, operator=True),
                     methods=['GET'], operation_id='previewAssetUpgrade')
router.add_api_route(
    _asset_upgrade, _write_endpoint(_asset_upgrade, apply_upgrade, AssetPlanRequest, AssetPlanReceipt, 200),
    methods=['POST'], operation_id='applyAssetUpgrade',
)
_workflow_config = _PREFIX + '/assets/workflow/{name}/configuration'
router.add_api_route(_workflow_config, _read_endpoint(_workflow_config, get_workflow_configuration,
                                                     WorkflowConfiguration, operator=True),
                     methods=['GET'], operation_id='getWorkflowConfiguration')
router.add_api_route(_workflow_config, _write_endpoint(_workflow_config, save_workflow_configuration,
                                                       WorkflowConfiguration, WorkflowConfiguration, 200),
                     methods=['POST'], operation_id='saveWorkflowConfiguration')
_integration_config = _PREFIX + '/integrations/configuration'
router.add_api_route(_integration_config, _read_endpoint(_integration_config, get_integration_configuration,
                                                        IntegrationConfiguration, operator=True),
                     methods=['GET'], operation_id='getIntegrationConfiguration')
router.add_api_route(_integration_config, _write_endpoint(_integration_config, save_integration_configuration,
                                                          IntegrationConfiguration, IntegrationConfiguration, 200),
                     methods=['POST'], operation_id='saveIntegrationConfiguration')
_update_check = _PREFIX + '/updates/check'
_update_install = _PREFIX + '/updates/install'
_feedback_path = _PREFIX + '/runs/{run_id}/rsi/feedback'
router.add_api_route(
    _feedback_path, _read_endpoint(_feedback_path, _for_run(_feedback_history), FeedbackHistory, operator=True),
    methods=['GET'], operation_id='getFeedbackHistory',
)
router.add_api_route(
    _feedback_path, _write_endpoint(_feedback_path, _feedback, FeedbackRequest, FeedbackReceipt, 200),
    methods=['POST'], operation_id='recordFeedback',
)
router.add_api_route(
    _update_check, _write_endpoint(_update_check, check_updates, UpdateCheckRequest, UpdateStatus, 200),
    methods=['POST'], operation_id='checkUpdates',
)
router.add_api_route(
    _update_install, _write_endpoint(_update_install, install_update, UpdateInstallRequest, UpdateStatus, 202),
    methods=['POST'], operation_id='installUpdate',
)
router.add_api_route(_action_options, _read_endpoint(_action_options, _for_run(run_actions.options),
                                                     mutations.RunActionOptions, operator=True),
                     methods=['GET'], operation_id='getRunActions')

router.add_api_route(
    _PREFIX + '/runs/{run_id}/interactions/{interaction_id}/answer',
    _write_endpoint(_PREFIX + '/runs/{run_id}/interactions/{interaction_id}/answer', _answer,
                    wire.InteractionAnswer, wire.ActionReceipt, 200),
    methods=['POST'], operation_id='answerInteraction',
)
router.add_api_route(
    _PREFIX + '/system/restart',
    _write_endpoint(_PREFIX + '/system/restart', _restart, wire.RestartRequest, wire.RestartReceipt, 202),
    methods=['POST'], operation_id='restartDaemon', status_code=202,
)

for _suffix, _name, _action, _body in (
    ('pause', 'pauseRun', run_actions.pause, mutations.RunRevisionRequest),
    ('resume', 'resumeRun', run_actions.resume, mutations.RunRevisionRequest),
    ('wake', 'requestRunWake', run_actions.wake, mutations.RunRevisionRequest),
    ('retry-ready', 'retryRunReady', run_actions.retry_ready, mutations.RunRevisionRequest),
    ('cancel', 'cancelRun', run_actions.cancel, mutations.CancelRunRequest),
    ('interaction-recover', 'recoverRunInteraction', run_actions.recover, mutations.RecoverInteractionRequest),
):
    _url = f'{_PREFIX}/runs/{{run_id}}/{_suffix}'
    router.add_api_route(_url, _write_endpoint(_url, _action, _body, mutations.RunMutationReceipt, 200),
                         methods=['POST'], operation_id=_name)
