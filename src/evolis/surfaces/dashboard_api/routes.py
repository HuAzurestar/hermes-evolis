"""FastAPI bindings for the frozen v1 operation set."""

import sqlite3
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import TypeAdapter, ValidationError
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse, Response

from evolis.contracts import dashboard as wire
from evolis.core.query import QueryNotFound
from evolis.core.run_store import RunConflictError

from . import actions, reads
from .access import APIError, authorize, error_response, profile_views
from .stream import invalidation_stream
from .validation import read_body, read_parameters

__all__ = ['router']

_PREFIX = '/api/v1/profiles/{profile}'
router = APIRouter()


def _read_endpoint(path: str, handler: Callable, model: type[wire.WireModel] | None):
    async def endpoint(request: Request) -> Response:
        state = request.app.state
        dashboard = state.dashboard
        try:
            authorize(request, dashboard, write=False)
            params = read_parameters(request, path, 'get')
            views = await run_in_threadpool(profile_views, dashboard, params.pop('profile'), write=False)
            if model is None:
                return await invalidation_stream(views, dashboard)
            result = await run_in_threadpool(handler, views, state, params)
        except (APIError, ValueError, QueryNotFound, OSError, sqlite3.Error) as error:
            return _failure(error)
        return _json_result(model, result)

    return endpoint


def _failure(error: Exception) -> JSONResponse:
    if isinstance(error, APIError):
        return error_response(error.status)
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


def _answer(views, params, data):
    return actions.answer(views, params['run_id'], params['interaction_id'], data)


def _restart(views, _params, data):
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
            result = await run_in_threadpool(handler, views, params, payload)
        except (APIError, ValueError, QueryNotFound, OSError, sqlite3.Error, ClientDisconnect) as error:
            return _failure(error)
        return _json_result(model, result, status)

    return endpoint


def _for_run(handler: Callable) -> Callable:
    def project(views, _state, params):
        return handler(views, params.pop('run_id'), params)

    return project


for _path, _operation, _handler, _model in (
    ('/runs', 'listRuns', lambda views, _state, params: reads.list_runs(views, params), wire.RunPage),
    ('/runs/{run_id}', 'getRun', _for_run(reads.get_run), wire.RunDetail),
    ('/runs/{run_id}/trajectory/tree', 'getTrajectoryTree', _for_run(reads.trajectory_tree), wire.TrajectoryTreePage),
    ('/runs/{run_id}/trajectory/events', 'listTrajectoryEvents', _for_run(reads.trajectory_events),
     wire.TrajectoryEventPage),
    ('/insights', 'getInsights', lambda views, _state, params: reads.insights(views, params), wire.HealthInsights),
    ('/system', 'getSystem', lambda views, state, _params: reads.system(views, state.dashboard), wire.SystemPanel),
    ('/release-notice', 'getReleaseNotice',
     lambda _views, state, _params: state.release_notice.read(), wire.ReleaseNotice),
    ('/events', 'subscribeInvalidations', invalidation_stream, None),
):
    router.add_api_route(_PREFIX + _path, _read_endpoint(_PREFIX + _path, _handler, _model), methods=['GET'],
                         operation_id=_operation)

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
