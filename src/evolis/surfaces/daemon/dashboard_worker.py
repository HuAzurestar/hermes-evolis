"""Compose the existing loopback Dashboard inside the detached daemon."""

from contextlib import suppress
from http import HTTPStatus
from http.client import HTTPConnection, HTTPException
from importlib import import_module
from pathlib import Path
from threading import Thread
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from evolis.surfaces.dashboard.dashboard import DashboardServer

__all__ = ['LocalDashboard', 'dashboard_responds']


class LocalDashboard:
    """Keep the Dashboard in the daemon's process and reuse its HTTP transport."""

    def __init__(self, profile_root: Path):
        self._server: DashboardServer | None = None
        self._thread = Thread(target=self._run, args=(profile_root,), name='evolis-loopback-dashboard', daemon=True)
        self._thread.start()

    def _run(self, profile_root: Path) -> None:
        # Loading the app and validating its Profile must not block Unix RPC.
        with suppress(ImportError, RuntimeError, ValueError, OSError):
            dashboard = import_module('evolis.surfaces.dashboard.dashboard')
            transport = import_module('evolis.surfaces.dashboard_api.transport')
            with dashboard.DashboardServer(0, profile_root) as server:
                self._server = server
                transport.run_dashboard(server)

    @property
    def port(self) -> int | None:
        server = self._server
        return server.server_port if server is not None else None

    @property
    def running(self) -> bool:
        return self._thread.is_alive()

    def request_stop(self) -> None:
        # The HTTP transport installs its own shutdown callback before serving.
        # The original one would block waiting for the unused stdlib serve loop.
        server = self._server
        if server is None:
            return
        shutdown = server.update_check.shutdown
        if shutdown != server.shutdown:
            shutdown()


def dashboard_responds(port: int) -> bool:
    """Require an HTTP response, not just a listening (prebound) socket."""
    connection = HTTPConnection('127.0.0.1', port, timeout=0.25)
    try:
        with suppress(OSError, HTTPException):
            connection.request('GET', '/')
            return connection.getresponse().status == HTTPStatus.OK
        return False
    finally:
        connection.close()
