"""Installable entry point for the Evolis launcher."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from .dashboard import DEFAULT_PORT, serve


def missing_dependency(parser: argparse.ArgumentParser, exc: ModuleNotFoundError,
                       source_dir: Path | None, argv: list[str]) -> int:
    if exc.name not in ('dotenv', 'ruamel', 'ruamel.yaml'):
        raise exc
    if source_dir is not None:
        venv = source_dir.parent / '.venv'
        python = venv / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
        if ((venv / 'pyvenv.cfg').is_file() and python.is_file()
                and Path(sys.prefix).resolve() != venv.resolve()):
            # Use this checkout, not an installed copy. Omitting source_dir in
            # the child prevents a retry loop if dependencies are still missing.
            code = ('import sys; sys.path.insert(0, sys.argv.pop(1)); '
                    'from evolis.cli import main; sys.exit(main())')
            try:
                result = subprocess.run([str(python), '-I', '-c', code, str(source_dir), *argv], check=False)
            except OSError as error:
                parser.error(f'cannot launch the checkout virtual environment: {error}')
            except KeyboardInterrupt:
                return 130
            return result.returncode if result.returncode >= 0 else 128 - result.returncode
        parser.error(f'Missing Python dependency ({exc.name}). From the checkout root, set up .venv once:\n'
                     f'  "{sys.executable}" -m venv .venv\n'
                     f'  "{python}" -m pip install -e .\n'
                     'Then retry the original command. No global Python packages are needed.')
    parser.error(f'Missing Python dependency ({exc.name}). In your chosen Python 3.10+ environment run:\n'
                 f'  "{sys.executable}" -m pip install "python-dotenv>=1.0,<2" "ruamel.yaml>=0.18,<0.20"\n'
                 'Then retry with that Python (or use a Hermes interpreter that already has these dependencies).')


def launch_tui(python, profile, settings):
    prefix = [str(python), '-I', '-m', 'hermes_cli.main', '--profile', profile]
    env = dict(os.environ)
    external = env.get('HERMES_TUI_DIR', settings.get('HERMES_TUI_DIR') or '')
    if external:
        directory = Path(external).expanduser().resolve()
        if not (directory / 'dist' / 'entry.js').is_file():
            print('evolis start: HERMES_TUI_DIR must point to a built Hermes ui-tui directory '
                  '(containing dist/entry.js).', file=sys.stderr)
            return 1
        env['HERMES_TUI_DIR'] = str(directory)

    # Read the effective config from the same Hermes runtime and explicit Profile
    # as the TUI. Do not mutate the profile, or infer a storage error from a blank model.
    model = subprocess.run([*prefix, 'config', 'get', 'model', '--json'],
                           env=env, stdout=subprocess.PIPE, encoding='utf-8', check=False)
    if model.returncode:
        return model.returncode
    try:
        selection = json.loads(model.stdout)
    except ValueError:
        print('evolis start: could not read the selected Profile model from Hermes.', file=sys.stderr)
        return 1
    if isinstance(selection, dict):
        selection = selection.get('default')
    if not isinstance(selection, str) or not selection.strip():
        print(f'evolis start: no model configured for Profile {profile!r}. '
              f'Run `hermes --profile {profile} model` to select a model and provider, then retry.',
              file=sys.stderr)
        return 1
    return subprocess.run([*prefix, '--tui'], env=env, check=False).returncode


def main(argv: list[str] | None = None, *, source_dir: Path | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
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
        try:
            from .run_store import RunStore
        except ModuleNotFoundError as exc:
            return missing_dependency(parser, exc, source_dir, argv)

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
        from dotenv import dotenv_values
        settings = dotenv_values(env_file, encoding="utf-8-sig", interpolate=False)
    except ModuleNotFoundError as exc:
        return missing_dependency(parser, exc, source_dir, argv)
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
            try:
                from evolis.lifecycle import Installation, LifecycleError, lifecycle, resolve_root
            except ModuleNotFoundError as exc:
                return missing_dependency(parser, exc, source_dir, argv)

            try:
                return lifecycle(args.command, Installation(resolve_root(python), python))
            except (LifecycleError, OSError, subprocess.CalledProcessError) as exc:
                print(f"evolis {args.command}: {exc}", file=sys.stderr)
                return 1
        code = launch_tui(python, profile, settings)
    except (OSError, ValueError, RuntimeError) as exc:
        parser.error(f"cannot launch HERMES_PYTHON: {exc}")
    except KeyboardInterrupt:
        return 130
    return code if code >= 0 else 128 - code


if __name__ == "__main__":
    sys.exit(main())
