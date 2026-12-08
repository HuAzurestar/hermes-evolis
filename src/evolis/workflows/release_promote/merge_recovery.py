"""Reconcile an ambiguous promotion merge under its original reservation."""

from collections.abc import Callable
from datetime import datetime

from ...connectors.git.workspace import WorkspaceError  # noqa: TID252 - relocatable Hermes payload
from ...connectors.github.github_delivery import TransientNetworkError  # noqa: TID252 - relocatable Hermes payload

__all__ = ['merge_time', 'merge_with_readback']


def merge_time(pr: dict) -> datetime | None:
    value = pr.get('merged_at')
    try:
        result = datetime.fromisoformat(value.replace('Z', '+00:00')) if isinstance(value, str) else None
    except ValueError:
        return None
    return result if result is not None and result.utcoffset() is not None else None


def merge_with_readback(send: Callable[[], object], read: Callable[[], dict],
                        reserve_retry: Callable[[], None]) -> None:
    """Permit one same-call retry only after exact, authoritative negative readback.

    No cross-call retry is allowed: a process that disappeared could still have
    a request in flight. The remote mutation always pins the same PR and head.
    """
    for attempt in range(2):
        try:
            reply = send()
        except TransientNetworkError:
            current = read()
            if current.get('merged') is True:
                return
            if attempt or not _still_mergeable(current):
                raise
            reserve_retry()
        else:
            if isinstance(reply, dict) and reply.get('merged') is True:
                return
            raise WorkspaceError('Merge outcome unconfirmed; read back this PR.')


def _still_mergeable(pr: dict) -> bool:
    return (pr.get('merged') is False and pr.get('state') == 'open' and pr.get('draft') is False
            and pr.get('mergeable') is True and pr.get('mergeable_state') == 'clean')
