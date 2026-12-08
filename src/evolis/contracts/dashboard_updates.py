"""Dashboard release-check status and requests."""

from typing import Literal

from .dashboard_mutations import NonEmpty, WireModel

__all__ = ['NewRelease', 'ReleaseNotice', 'ReleaseStatus', 'UpdateCheckRequest', 'UpdateStatus', 'update_operations']


class NewRelease(WireModel):
    channel: Literal['stable', 'preview']
    version: NonEmpty


class ReleaseNotice(WireModel):
    current_version: NonEmpty
    checking: bool
    update: NewRelease | None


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
    operation('/release-notice', 'getReleaseNotice',
              'Read the cached CLI release notice; refresh asynchronously without installing or restarting.',
              ReleaseNotice)
    operation('/updates', 'getUpdates', 'Read the listener-wide cached release status.', UpdateStatus)
    operation('/updates/check', 'checkUpdates', 'Request a release lookup, never an install. Operator proxy required.',
              UpdateStatus, body=UpdateCheckRequest)
