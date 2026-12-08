"""Serve the combined FastAPI and legacy Dashboard on the prebound loopback socket."""

from asyncio import Event

from uvicorn import Config, Server

from evolis.surfaces.dashboard.dashboard import DashboardServer

from .app import create_app

__all__ = ['run_dashboard']


class _DashboardListener(Server):
    def __init__(self, config: Config, stream_shutdown: Event):
        super().__init__(config)
        self.stream_shutdown = stream_shutdown

    async def shutdown(self, sockets=None) -> None:
        # End long-lived responses before Uvicorn waits for requests to drain.
        self.stream_shutdown.set()
        await super().shutdown(sockets)


def run_dashboard(dashboard: DashboardServer) -> None:
    # Reject duplicate Content-Length at the parser instead of coalescing it
    # before the legacy and API body checks can enforce a single length.
    app = create_app(dashboard)
    config = Config(app, http='httptools', ws='none', proxy_headers=False,
                    access_log=False, server_header=False, log_level='warning', timeout_graceful_shutdown=5)
    server = _DashboardListener(config, app.state.stream_shutdown)

    def shutdown() -> None:
        server.should_exit = True

    # The updater must stop this listener, not the unused stdlib serve loop.
    dashboard.update_check.shutdown = shutdown
    server.run(sockets=[dashboard.socket])
