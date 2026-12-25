"""Profile-local Gateway history. Window membership is the last dated observation of a call."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

from evolis.contracts.dashboard_gateway import GatewayDetail, GatewayOperation, GatewayPage
from evolis.gateway.daemon_history import daemon_calls
from evolis.gateway.history_multica import multica
from evolis.gateway.history_runs import project_runs
from evolis.gateway.history_sources import Sources, indexed, journals, ledger

__all__ = ['get_operation', 'list_operations']

_PAGE = 200


def _read(root: Path, profile: str, hours: int, endpoint: str | None) -> Sources:
    now = datetime.now(timezone.utc)
    start = now - timedelta(hours=hours)
    src = Sources(root.resolve(), profile, start.isoformat(timespec='microseconds'),
                  now.isoformat(timespec='microseconds'))
    if endpoint in (None, 'gateway'):
        ledger(src)
        with src.isolate():
            daemon_calls(src)
    if endpoint in (None, 'multica'):
        with src.isolate():
            multica(src)
    if endpoint != 'gateway':
        for reader in (indexed, journals, project_runs):
            with src.isolate():
                reader(src)
    return src


def _visible(src: Sources, op: GatewayOperation, endpoint: str | None) -> bool:
    if endpoint is not None and op.endpoint != endpoint:
        return False
    if op.updated_at is None:
        src.partial = True
        return False
    return src.since <= op.updated_at <= src.until


def list_operations(profile_root: Path, profile: str, window_hours: int, endpoint: str | None) -> GatewayPage:
    src = _read(profile_root, profile, window_hours, endpoint)
    items = [op for call in src.calls if _visible(src, op := call.summary(), endpoint)]
    items.sort(key=lambda op: (op.updated_at or '', op.operation_id), reverse=True)
    return GatewayPage(profile=profile, items=items[:_PAGE], partial=src.partial,
                       truncated=src.truncated or len(items) > _PAGE, window_hours=window_hours)


def get_operation(profile_root: Path, profile: str, window_hours: int, endpoint: str | None,
                  operation_id: str) -> GatewayDetail | None:
    src = _read(profile_root, profile, window_hours, endpoint)
    for call in src.calls:
        if call.key == operation_id and _visible(src, op := call.summary(), endpoint):
            return GatewayDetail(profile=profile, operation=op, steps=call.steps)
    return None
