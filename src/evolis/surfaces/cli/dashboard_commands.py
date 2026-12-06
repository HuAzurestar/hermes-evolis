"""Dashboard launch modes and legacy flag handling."""

import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from importlib import import_module
from pathlib import Path

from evolis.adapters.hermes import updates
from evolis.surfaces.dashboard.dashboard import DEFAULT_PORT

from .dashboard_flags import warn_dashboard_flags
from .trajectory_commands import load_pricing

__all__ = ["DashboardHost", "dashboard_command"]

MAX_PORT = 65535


@dataclass(frozen=True)
class DashboardHost:
    serve: Callable[..., None]
    profile_homes: Callable[[], tuple[Path, str]]
    active_home: Callable[[], str | None]


def _remote_dashboard(args, dashboard, host):
    preview = import_module("evolis.surfaces.dashboard.preview_serve")
    if args.profile_root is None or args.preview_profile_root:
        dashboard.error('remote preview requires one disposable --profile-root')
    data_root, _ = host.profile_homes()
    active = host.active_home()
    root = preview.ensure_fixture_root(args.profile_root, data_root, *([active] if active else []),
                                       scratch=Path(active).resolve() / 'cache' / 'scratch' if active else None)
    cfg = preview.load_preview_config(args.preview_config) if args.preview_config else {}
    origin = args.public_origin if args.public_origin is not None else cfg.get('public_origin')
    base = args.base_path if args.base_path is not None else cfg.get('base_path', '')
    users = args.allow_tailscale_user or cfg.get('allow_tailscale_users', [])
    via_serve = args.tailscale_serve or cfg.get('tailscale_serve', False)
    direct = args.tailscale_direct or cfg.get('tailscale_direct', False)
    if not origin or not users or via_serve == direct:
        dashboard.error('remote preview requires public_origin, allowed Tailscale logins and exactly one transport')
    port = DEFAULT_PORT if args.port is None else args.port
    preview.serve_remote_preview(root, port, origin, base, users, direct=direct)


def dashboard_command(args, dashboard, source_dir, *, host: DashboardHost, on_missing):
    if args.port is not None and not 0 <= args.port <= MAX_PORT:
        dashboard.error("--port must be between 0 and 65535")
    warn_dashboard_flags(profile=args.profile, platform_preview=args.platform_preview)
    if args.preview_profile_root and args.profile_root is None:
        dashboard.error("--preview-profile-root requires --profile-root")
    try:
        if (args.preview_config or args.public_origin is not None or args.base_path is not None
                or args.allow_tailscale_user or args.tailscale_serve or args.tailscale_direct):
            _remote_dashboard(args, dashboard, host)
            return 0
        dashboard_serve = (host.serve if source_dir is None
                           else partial(host.serve, running_version=updates.package_version(source_dir)))
        if args.pricing is not None:
            stats = import_module("evolis.core.trajectory.trajectory_stats")
            dashboard_serve = partial(dashboard_serve, pricing=load_pricing(args.pricing, stats.Pricing))
        if args.hooks_only:
            dashboard_serve(args.port, None)
        elif args.profile_root is not None:
            dashboard_serve(args.port, args.profile_root.expanduser(),
                            platform_preview=True, preview_roots=args.preview_profile_root)
        else:
            root, initial = host.profile_homes()
            dashboard_serve(args.port, data_root=root, initial_profile=initial)
    except ModuleNotFoundError as exc:
        return on_missing(exc)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        dashboard.error(f"cannot run dashboard: {exc}")
    except KeyboardInterrupt:
        return 0
    return 0
