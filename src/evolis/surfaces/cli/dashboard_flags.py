"""Notices for Dashboard compatibility flags that no longer affect routing."""

import sys
from pathlib import Path

__all__ = ['dashboard_parser', 'warn_dashboard_flags']


def dashboard_parser(commands, *, default_port: int):
    dashboard = commands.add_parser("dashboard", help="Browse local Run records and Hook requests")
    dashboard.add_argument("--port", type=int, default=default_port,
                           help=f"Local port (default: {default_port}; 0 selects a free port)")
    dashboard_modes = dashboard.add_mutually_exclusive_group()
    dashboard.add_argument('--pricing', type=Path, help='Offline trajectory pricing JSON for Dashboard Insights')
    dashboard_modes.add_argument("--profile", help="Deprecated and ignored; choose a Profile in the Dashboard")
    dashboard_modes.add_argument("--profile-root", type=Path, help="Offline mode for a specific Profile directory")
    dashboard_modes.add_argument("--hooks-only", action="store_true",
                                 help="Show Hook requests without opening a Profile")
    dashboard.add_argument("--platform-preview", action="store_true",
                           help="Deprecated (removed in v0.5) and ignored; the workflow console is on by default")
    dashboard.add_argument("--preview-profile-root", action="append", type=Path, default=[],
                           help="Additional directory selectable in an explicit --profile-root preview (repeatable)")
    dashboard.add_argument('--preview-config', type=Path, help='Read an explicit remote-preview JSON configuration')
    dashboard.add_argument('--public-origin', help='HTTPS origin of the dedicated tailnet preview')
    dashboard.add_argument('--base-path', help='Optional mount prefix, for example /preview/qa')
    dashboard.add_argument('--allow-tailscale-user', action='append', default=[], metavar='LOGIN',
                           help='Allow an exact Tailscale login in remote preview (repeatable)')
    dashboard.add_argument('--tailscale-serve', action='store_true',
                           help='Own a temporary foreground Tailscale Serve mapping')
    dashboard.add_argument('--tailscale-direct', action='store_true',
                           help='Serve HTTPS on the local tailnet IPv4 address without a proxy')
    return dashboard


def warn_dashboard_flags(*, profile: str | None, platform_preview: bool) -> None:
    if profile is not None:
        sys.stderr.write('Warning: dashboard --profile is ignored and will be removed in v0.5; '
                         'choose a Profile in the Dashboard.\n')
    if platform_preview:
        sys.stderr.write('Warning: dashboard --platform-preview is ignored and will be removed in v0.5; '
                         'the workflow console is on by default in Profile mode.\n')
