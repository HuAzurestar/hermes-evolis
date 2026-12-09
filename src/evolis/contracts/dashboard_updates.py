"""Dashboard release-check status and requests."""

from typing import Annotated, Literal

from pydantic import StringConstraints

from .dashboard_mutations import NonEmpty, WireModel

__all__ = ['NewRelease', 'ReleaseNotice', 'ReleaseStatus', 'UpdateCheckRequest', 'UpdateStatus',
           'UpdateInstallRequest', 'update_operations']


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
    tag: NonEmpty | None = None
    commit: NonEmpty | None = None


class UpdateStatus(WireModel):
    current_version: NonEmpty
    include_test: bool
    state: Literal['idle', 'busy', 'checked', 'unavailable', 'installed', 'install_failed']
    releases: list[ReleaseStatus]


class UpdateCheckRequest(WireModel):
    include_test: bool


class UpdateInstallRequest(WireModel):
    channel: Literal['stable', 'preview', 'test']
    tag: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    commit: Annotated[str, StringConstraints(pattern=r'^[0-9a-f]{40}$')]
    confirm: Literal['install']


def update_operations(operation):
    operation('/release-notice', 'getReleaseNotice',
              'Read the cached CLI release notice; refresh asynchronously without installing or restarting.',
              ReleaseNotice)
    operation('/updates', 'getUpdates', 'Read the listener-wide cached release status.', UpdateStatus)
    operation('/updates/check', 'checkUpdates', 'Request a release lookup, never an install. Operator proxy required.',
              UpdateStatus, body=UpdateCheckRequest)
    operation('/updates/install', 'installUpdate',
              'Request installation of the exact checked release. Operator proxy required.',
              UpdateStatus, body=UpdateInstallRequest, accepted=True)
