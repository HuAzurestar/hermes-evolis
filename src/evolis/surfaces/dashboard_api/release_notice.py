"""Non-blocking release notification shared by all Profiles on a listener."""

from threading import Lock, Thread
from time import monotonic
from typing import Literal

from evolis.adapters.hermes import updates
from evolis.contracts.dashboard_updates import NewRelease, ReleaseNotice

__all__ = ['ReleaseNoticeCache']

_CHECK_INTERVAL = 900


def _newer_release(current: str) -> NewRelease | None:
    # The default resolver uses one bounded, non-interactive ls-remote. Heat
    # tests are opt-in and require additional develop/commit verification.
    releases = updates.check_releases()
    latest: NewRelease | None = None
    version = current
    channels: tuple[Literal['stable', 'preview'], ...] = ('stable', 'preview')
    for channel in channels:
        if (release := releases.get(channel)) is not None and release.newer_than(version):
            version = str(release.version)
            latest = NewRelease(channel=channel, version=version)
    return latest


class ReleaseNoticeCache:
    def __init__(self, current_version: str):
        self._current = current_version
        self._lock = Lock()
        self._checking = False
        self._next_check = monotonic()
        self._latest: NewRelease | None = None

    def read(self) -> ReleaseNotice:
        with self._lock:
            if not self._checking and monotonic() >= self._next_check:
                self._checking = True
                Thread(target=self._refresh, daemon=True).start()
            return ReleaseNotice(current_version=self._current, checking=self._checking, update=self._latest)

    def _refresh(self) -> None:
        latest = None
        try:
            latest = _newer_release(self._current)
        except (updates.UpdateError, ModuleNotFoundError, UnicodeError):
            # No release notice on failure; never project repository diagnostics.
            pass
        finally:
            with self._lock:
                self._latest = latest
                self._next_check = monotonic() + _CHECK_INTERVAL
                self._checking = False
