"""Dashboard release-check status and requests."""

from typing import Literal

from .dashboard_mutations import NonEmpty, WireModel

__all__ = ['ReleaseStatus', 'UpdateCheckRequest', 'UpdateStatus', 'update_operations']


class ReleaseStatus(WireModel):
    channel: Literal['stable', 'preview', 'test']
    version: NonEmpty
    newer: bool


class UpdateStatus(WireModel):
    current_version: NonEmpty
    include_test: bool
    state: Literal['idle', 'busy', 'checked', 'unavailable', 'installed']
    releases: list[ReleaseStatus]


class UpdateCheckRequest(WireModel):
    include_test: bool


def update_operations(operation):
    operation('/updates', 'getUpdates', 'Read the listener-wide cached release status.', UpdateStatus)
    operation('/updates/check', 'checkUpdates', 'Request a release lookup, never an install. Operator proxy required.',
              UpdateStatus, body=UpdateCheckRequest)
