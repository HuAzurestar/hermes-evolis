"""Installable entry point for the Evolis launcher."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from dotenv import dotenv_values

from .dashboard import DEFAULT_PORT, serve


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="evolis", description="Launch Hermes for Evolis.")
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("start", help="Open the Hermes TUI with an existing profile")
    start.add_argument("--profile", help="Existing Hermes profile (default: EVOLIS_PROFILE or evolis)")
    commands.add_parser("install", help="Install or repair the dedicated evolis profile")
    commands.add_parser("doctor", help="Inspect the Evolis installation without changing it")
    commands.add_parser("uninstall", help="Unregister Evolis and retain profile data")
    dashboard = commands.add_parser("dashboard", help="Run the local dummy event dashboard")
    dashboard.add_argument("--port", type=int, default=DEFAULT_PORT,
                           help=f"Local port (default: {DEFAULT_PORT}; 0 selects a free port)")
    run = commands.add_parser("run", help="Query committed Run snapshots offline")
    run_commands = run.add_subparsers(dest="run_command", required=True)
    show = run_commands.add_parser("show", help="Print one Run as JSON")
    show.add_argument("run_id")
    show.add_argument("--profile-root", required=True, type=Path, help="Path to the Evolis Profile")
    args = parser.parse_args(argv)

    if args.command == "run":
        from .run_store import RunStore

        try:
            snapshot = RunStore(args.profile_root).read(args.run_id)
        except (OSError, ValueError) as exc:
            print(f"evolis run show: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(snapshot, indent=2))
        return 0

    if args.command == "dashboard":
        if not 0 <= args.port <= 65535:
            dashboard.error("--port must be between 0 and 65535")
        try:
            serve(args.port)
        except OSError as exc:
            dashboard.error(f"cannot run dashboard: {exc}")
        except KeyboardInterrupt:
            return 0
        return 0

    env_file = Path.cwd() / ".env"
    try:
        settings = dotenv_values(env_file, encoding="utf-8-sig", interpolate=False)
    except (OSError, UnicodeError) as exc:
        parser.error(f"cannot read .env: {exc}")

    profile = "evolis"
    if args.command == "start":
        profile = args.profile
        if profile is None:
            profile = os.environ.get("EVOLIS_PROFILE", settings.get("EVOLIS_PROFILE") or "evolis")
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", profile):
            parser.error("--profile / EVOLIS_PROFILE must be a valid Hermes profile name")

    configured = os.environ.get("HERMES_PYTHON", settings.get("HERMES_PYTHON") or "")
    if not configured:
        parser.error("HERMES_PYTHON is required; set it to the Python executable in your Hermes installation")
    try:
        python = Path(os.path.abspath(Path(configured).expanduser()))
        if not python.is_file():
            parser.error(f"HERMES_PYTHON is not a file: {python}")
        if os.name == "nt" and python.suffix.lower() != ".exe":
            parser.error(f"HERMES_PYTHON must point directly to python.exe: {python}")
        if args.command != "start":
            from evolis.lifecycle import Installation, LifecycleError, lifecycle, resolve_root

            try:
                return lifecycle(args.command, Installation(resolve_root(python), python))
            except (LifecycleError, OSError, subprocess.CalledProcessError) as exc:
                print(f"evolis {args.command}: {exc}", file=sys.stderr)
                return 1
        result = subprocess.run(
            [str(python), "-I", "-m", "hermes_cli.main", "--profile", profile, "--tui"],
            check=False,
        )
    except (OSError, ValueError, RuntimeError) as exc:
        parser.error(f"cannot launch HERMES_PYTHON: {exc}")
    except KeyboardInterrupt:
        return 130
    return result.returncode if result.returncode >= 0 else 128 - result.returncode


if __name__ == "__main__":
    sys.exit(main())
