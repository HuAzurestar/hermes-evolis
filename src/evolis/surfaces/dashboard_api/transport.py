"""Serve the combined FastAPI and legacy Dashboard on the prebound loopback socket."""

from uvicorn import Config, Server

from evolis.surfaces.dashboard.dashboard import DashboardServer

from .app import create_app

__all__ = ['run_dashboard']


def run_dashboard(dashboard: DashboardServer) -> None:
    # Reject duplicate Content-Length at the parser instead of coalescing it
    # before the legacy and API body checks can enforce a single length.
    config = Config(create_app(dashboard), http='httptools', ws='none', proxy_headers=False,
                    access_log=False, server_header=False, log_level='warning', timeout_graceful_shutdown=5)
    server = Server(config)

    def shutdown() -> None:
        server.should_exit = True

    # The updater must stop this listener, not the unused stdlib serve loop.
    dashboard.update_check.shutdown = shutdown
    server.run(sockets=[dashboard.socket])
