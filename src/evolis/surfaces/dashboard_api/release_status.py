"""Expose a safe snapshot of the listener's existing release checker."""

from evolis.contracts.dashboard_updates import ReleaseStatus, UpdateCheckRequest, UpdateStatus

from .access import APIError

__all__ = ['check_updates', 'get_updates']


def get_updates(views, dashboard, _params) -> UpdateStatus:
    if not views.integrations_enabled:
        raise APIError(403)
    service = dashboard.update_check
    with service.lock:
        version, include_test, result = service.version, service.include_test, service.result
        if service.pending:
            return UpdateStatus(current_version=version, include_test=include_test, state='busy', releases=[])
        if service.finished:
            return UpdateStatus(current_version=version, include_test=include_test, state='installed', releases=[])
    if not isinstance(result, dict):
        return UpdateStatus(current_version=version, include_test=include_test, releases=[],
                            state='idle' if result is None else 'unavailable')
    releases = [ReleaseStatus(channel=channel, version=str(result[channel].version),
                              newer=result[channel].newer_than(version))
                for channel in ('stable', 'preview', 'test') if channel in result]
    return UpdateStatus(current_version=version, include_test=include_test, state='checked', releases=releases)


def check_updates(views, dashboard, params, payload: UpdateCheckRequest) -> UpdateStatus:
    if not views.integrations_enabled:
        raise APIError(403)
    dashboard.update_check.check(payload.include_test)
    return get_updates(views, dashboard, params)
