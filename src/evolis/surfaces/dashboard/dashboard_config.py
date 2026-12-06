"""Profile config observation for the existing IPv4 loopback Dashboard."""

from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Literal

from evolis.core.config.profile import dashboard_profiles
from evolis.core.config.snapshot import ConfigStore, DashboardSettings

__all__ = ['DEFAULT_PORT', 'HOST', 'ConfiguredDashboardServer', 'DashboardConfigStatus', 'listener_profile']

HOST = '127.0.0.1'
DEFAULT_PORT = 8765
ConfigIssueCode = Literal['invalid_config', 'unsupported_config']


@dataclass(frozen=True)
class DashboardConfigStatus:
    generation: int
    error: ConfigIssueCode | None
    restart_required: bool


def listener_profile(profile_root: str | Path | None, data_root: str | Path | None,
                     initial_profile: str, *, platform_preview: bool) -> Path | None:
    """Pin ownership at startup; viewing another Profile never retargets the listener."""
    if data_root is not None:
        profiles = dashboard_profiles(Path(data_root).resolve())
        return profiles.get(initial_profile, profiles['default'])
    if profile_root is not None and not platform_preview:
        return Path(profile_root).resolve()
    return None


def _supported(settings: DashboardSettings) -> bool:
    # Preserve the exact Host/peer checks. Never resolve a name to decide where to bind.
    return settings.exposure_mode == 'local' and settings.listen_host in (HOST, 'localhost')


def _listener(settings: DashboardSettings) -> tuple[str, int, str]:
    return settings.listen_host, settings.listen_port, settings.exposure_mode


class ConfiguredDashboardServer(HTTPServer):
    """Own the config observer for the lifetime of the prebound socket."""

    def __init__(self, port: int | None, handler: type[BaseHTTPRequestHandler], *, config_root: Path | None):
        self._config = None
        self._startup_listener: tuple[str, int, str] | None = None
        if config_root is not None:
            overrides = {} if port is None else {'dashboard': {'listen_port': port}}
            self._config = ConfigStore(config_root, cli=overrides)
            settings = self._config.pin().settings.dashboard
            if not _supported(settings):
                raise ValueError('Local Dashboard supports only 127.0.0.1 or localhost in local mode.')
            self._startup_listener = _listener(settings)
            port = settings.listen_port
        super().__init__((HOST, DEFAULT_PORT if port is None else port), handler)
        if self._config is not None:
            try:
                self._config.start()
            except Exception:
                self.server_close()
                raise

    def server_close(self) -> None:
        if self._config is not None:
            self._config.close()
        super().server_close()

    def config_status(self, root: Path) -> DashboardConfigStatus | None:
        store = self._config
        if store is None:
            return None
        while True:
            snapshot = store.pin()
            if snapshot.root != root:
                return None
            invalid = store.last_error is not None
            if snapshot is store.pin():
                break
        settings = snapshot.settings.dashboard
        error = 'invalid_config' if invalid else None if _supported(settings) else 'unsupported_config'
        return DashboardConfigStatus(snapshot.generation, error, _listener(settings) != self._startup_listener)
