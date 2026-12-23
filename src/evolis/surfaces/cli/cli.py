"""Installable entry point for the Evolis launcher."""

import argparse
import json
import os
import shutil
import subprocess
import sys
from importlib import import_module
from pathlib import Path

from evolis.adapters.hermes import updates
from evolis.adapters.hermes.child_env import generic_child_env
from evolis.core.config import environment, environment_value
from evolis.core.config.profile import DEFAULT_PROFILE, is_managed, valid_name, validate_managed_name
from evolis.surfaces.dashboard.dashboard import DEFAULT_PORT, serve

from . import benchmark_export, bootstrap, config_command, friction_export, run_commands, train_commands
from .daemon_commands import add_daemon_parsers, daemon_command
from .dashboard_commands import DashboardHost, dashboard_command
from .dashboard_flags import dashboard_parser
from .hook_command import add_hook_parser, hook_command
from .management_args import management_parsers
from .trajectory_commands import trajectory_command, trajectory_parser
from .up_command import add_up_parser, up_command

__all__ = ["launch_tui", "main", "missing_dependency"]


def _profile_options(parser, *, required=False):
    options = parser.add_mutually_exclusive_group(required=required)
    label = "Hermes profile name"
    options.add_argument("--profile", help=(label if required else f"{label} (default: {DEFAULT_PROFILE})"))
    options.add_argument("--profile-root", type=Path, help="Use a specific Profile directory directly")


def _dashboard_homes():
    launcher = shutil.which('hermes')
    if not launcher:
        raise ValueError('Hermes command not found on PATH; use --profile-root for offline viewing')

    def home(*selector):
        try:
            result = subprocess.run([os.path.abspath(launcher), *selector, 'config', 'path'],
                                    env={**generic_child_env(), 'PYTHONIOENCODING': 'utf-8'}, capture_output=True,
                                    encoding='utf-8-sig', timeout=20, check=False)
            lines = result.stdout.strip().splitlines()
            if result.returncode == 0 and len(lines) == 1:
                config = Path(lines[0])
                if config.is_absolute() and config.name == 'config.yaml':
                    return config.parent.resolve()
        except (UnicodeError, RuntimeError, ValueError, OSError, subprocess.TimeoutExpired):
            pass
        return None

    root = home('--profile', 'default')
    if root is None or root.parent == root or not root.is_dir():
        raise ValueError('could not resolve the Hermes data root')
    active = home()
    initial = active.name if active is not None and active.parent == root / 'profiles' else 'default'
    return root, initial


def _named_profile_root(profile: str, command: list[str], parser: argparse.ArgumentParser,
                        *, managed: bool = False) -> Path:
    try:
        result = subprocess.run([*command, "--profile", profile, "config", "path"],
                                env={**generic_child_env(), "PYTHONIOENCODING": "utf-8"}, capture_output=True,
                                encoding="utf-8-sig", timeout=20, check=False)
        lines = result.stdout.strip().splitlines()
        if result.returncode == 0 and len(lines) == 1:
            config = Path(lines[0])
            if config.is_absolute() and config.name == "config.yaml":
                home = config.parent
                if managed and home.exists() and (home.name != profile or home.parent.name != 'profiles' or
                                config.resolve() != config or not is_managed(home)):
                    parser.error(f"Hermes Profile {profile!r} is not managed by Evolis at the expected path; "
                                 "existing unmanaged Profiles are not adopted")
                if config.is_file():
                    return home
    except (UnicodeError, ValueError, subprocess.TimeoutExpired):
        pass
    hint = (f"run `evolis install --profile {profile}` to create a new managed Profile" if managed else
            "check `hermes profile list` or pass --profile-root explicitly")
    parser.error(f"could not resolve an existing Hermes Profile {profile!r}; {hint}")


def _managed_name(profile, parser):
    try:
        validate_managed_name(profile)
    except ValueError as exc:
        parser.error(f"--profile: {exc}")
    return profile


def _profile_root(args, parser: argparse.ArgumentParser, *, managed=False) -> Path:
    if args.profile_root is not None:
        return args.profile_root.expanduser()
    profile = config_command.select_profile(args.profile)
    if managed:
        _managed_name(profile, parser)
    elif not valid_name(profile):
        parser.error("--profile must be a valid Hermes profile name")
    launcher = shutil.which("hermes")
    if not launcher:
        parser.error("Hermes command not found on PATH; use --profile-root to open a Profile directory directly")
    try:
        return _named_profile_root(profile, [os.path.abspath(launcher)], parser, managed=managed)
    except OSError as exc:
        parser.error(f"could not resolve an existing Hermes Profile {profile!r}: {exc}")


def missing_dependency(parser: argparse.ArgumentParser, exc: ModuleNotFoundError,
                       source_dir: Path | None, argv: list[str]) -> int:
    if exc.name not in ('dotenv', 'ruamel', 'ruamel.yaml'):
        raise exc
    if source_dir is not None:
        try:
            code = bootstrap.retry_source(source_dir, argv)
        except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
            parser.error(f'could not prepare or run the local Evolis environment: {error}')
        except KeyboardInterrupt:
            return 130
        return code if code >= 0 else 128 - code
    parser.error(f'Missing Python dependency ({exc.name}). In your chosen Python 3.10+ environment run:\n'
                 f'  "{sys.executable}" -m pip install "python-dotenv>=1.0,<2" "ruamel.yaml>=0.18,<0.20"\n'
                 'Then retry with that Python (or use a Hermes interpreter that already has these dependencies).')


def launch_tui(command, profile, settings, env_file):
    prefix = [*command, '--profile', profile]
    # The TUI can host the vault-owning Evolis plugin; its config probe cannot.
    env = environment.process_environment()
    if env_file is not None:
        env[environment.INTERNAL_LAUNCHER_ENV_FILE] = env[environment.LAUNCHER_ENV_FILE] = str(env_file.resolve())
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
                           env=generic_child_env(env), stdout=subprocess.PIPE, encoding='utf-8', check=False)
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
    version = f'evolis {updates.package_version(source_dir)}' if '--version' in argv else 'evolis'
    parser.add_argument('--version', action='version', version=version)
    commands = parser.add_subparsers(dest="command", required=True)
    start, management = management_parsers(commands)
    add_hook_parser(commands, _profile_options)
    add_daemon_parsers(commands, _profile_options)
    add_up_parser(commands)
    train_commands.add_train_parser(commands, _profile_options)
    dashboard = dashboard_parser(commands, default_port=DEFAULT_PORT)
    config_command.add_parser(commands, _profile_options)
    legacy_runs = config_command.storage_parser(commands, _profile_options)
    query_options = argparse.ArgumentParser(add_help=False)
    query_options.add_argument("--json", action="store_true", help="Print the versioned JSON read model")
    run_commands.run_parsers(commands, query_options, _profile_options)
    trajectory_actions = trajectory_parser(commands, query_options, _profile_options)
    for exporter in (friction_export, benchmark_export):
        leaf = exporter.add_parser(trajectory_actions, _profile_root, missing_dependency)
        _profile_options(leaf)
        leaf.set_defaults(profile_parser=leaf)

    args = parser.parse_args(argv)

    if args.command in ('storage', 'config'):
        return _configuration_command(args, legacy_runs, parser, source_dir, argv)
    standalone = {'up': _up_command, 'update': _update_command, 'hook': _daemon_stdio_command, 'train': _train_command,
                  'daemon': _daemon_stdio_command, 'mcp': _daemon_stdio_command}
    if args.command in standalone:
        return standalone[args.command](args, parser, source_dir, argv)
    if args.command == 'trajectory':
        return _trajectory_dispatch(args, parser, source_dir, argv)
    if args.command in {'workflow', 'run', 'task', 'events'}:
        return _run_query_command(args, parser, source_dir, argv)
    if args.command == 'dashboard':
        host = DashboardHost(serve, _dashboard_homes, _hermes_home)
        return dashboard_command(args, dashboard, source_dir, host=host,
                                 on_missing=_missing_handler(parser, source_dir, argv))
    managed = start if args.command == 'start' else management[args.command]
    return _hermes_command(args, managed, parser, source_dir, argv)

def _up_command(args, parser, source_dir, argv):
    return up_command(args, on_missing=_missing_handler(parser, source_dir, argv))

def _train_command(args, parser, source_dir, argv):
    try:
        execution = import_module('.train_execute', __package__)
        return execution.train_command(args, _profile_root)
    except ModuleNotFoundError as exc:
        return missing_dependency(parser, exc, source_dir, argv)


def _daemon_stdio_command(args, parser, source_dir, argv):
    if args.command == 'hook':
        return hook_command(args, profile_root=_profile_root)
    return daemon_command(args, profile_root=_profile_root, on_missing=_missing_handler(parser, source_dir, argv))


def _import_storage(args, legacy_runs, parser, source_dir, argv):
    import sqlite3

    try:
        from ...storage.database import Database
        from ...storage.legacy import import_legacy_runs

        profile = _profile_root(args, legacy_runs)
        database = Database.for_profile(profile)
        count = import_legacy_runs(profile, database)
    except ModuleNotFoundError as exc:
        return missing_dependency(parser, exc, source_dir, argv)
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f'evolis storage import-runs: {exc}', file=sys.stderr)
        return 1
    print(f'Imported {count} Run snapshot(s) into {database.path}')
    return 0


def _update_command(args, parser, source_dir, argv):
    from ...adapters.hermes.updates import UpdateError, update
    try:
        if args.check:
            return update(args.channel, check=True, source_dir=source_dir)
        return import_module('.update_command', __package__).install(args.channel, source_dir)
    except ModuleNotFoundError as exc:
        return missing_dependency(parser, exc, source_dir, argv)
    except KeyboardInterrupt:
        return 130
    except UpdateError as exc:
        print(f'evolis update: {exc}', file=sys.stderr)
        return 1

def _trajectory_dispatch(args, parser, source_dir, argv):
    if handler := getattr(args, 'trajectory_handler', None):
        return handler(args, parser, source_dir, argv)
    return trajectory_command(args, profile_root=_profile_root,
                              on_missing=_missing_handler(parser, source_dir, argv))


def _missing_handler(parser, source_dir, argv):
    def on_missing(exc):
        return missing_dependency(parser, exc, source_dir, argv)
    return on_missing


def _execution_command(args, parser, source_dir, argv):
    # Keep the historical patch point used by callers of evolis.cli.
    return run_commands.execution_command(args, _missing_handler(parser, source_dir, argv))

def _run_query_command(args, parser, source_dir, argv):
    args.profile_root = _profile_root(args, args.profile_parser)
    if args.command == "run" and args.query_action in run_commands.RUN_CONTROL:
        return _execution_command(args, parser, source_dir, argv)
    return run_commands.offline_query(args, _missing_handler(parser, source_dir, argv))


def _hermes_home():
    return environment_value('HERMES_HOME') or None


def _hermes_launcher(configured, parser: argparse.ArgumentParser):
    python = None
    if configured:
        python = Path(os.path.abspath(Path(configured).expanduser()))
        if not python.is_file():
            parser.error(f"HERMES_PYTHON is not a file: {python}")
        if os.name == "nt" and python.suffix.lower() != ".exe":
            parser.error(f"HERMES_PYTHON must point directly to python.exe: {python}")
        command = [str(python), '-I', '-m', 'hermes_cli.main']
    else:
        launcher = shutil.which('hermes')
        if not launcher:
            parser.error("Hermes command not found on PATH; install Hermes and verify `hermes --version`")
        command = [os.path.abspath(launcher)]
    return command, python


def _install_asset_options(args, managed):
    asset_action = asset_name = None
    if args.command == 'install':
        asset_action = args.asset_action
        for action in ('preview', 'add', 'upgrade', 'configure', 'remove'):
            if (name := getattr(args, f'{action}_asset')) is not None:
                asset_action, asset_name = action, name
        if (asset_action == 'configure') != (args.definition is not None):
            managed.error('--definition and --configure-asset must be supplied together')
        if asset_action is not None and args.inherit_default_model:
            managed.error('--inherit-default-model is for Profile install, not asset operations')

    return asset_action, asset_name


def _manage_installation(args, launcher, source, argv, asset):
    command, python = launcher
    parser, source_dir = source
    asset_action, asset_name = asset

    try:
        from evolis.lifecycle import Installation, LifecycleError, lifecycle, resolve_root
    except ModuleNotFoundError as exc:
        return missing_dependency(parser, exc, source_dir, argv)

    try:
        if python is not None:
            root = resolve_root(python)
        else:
            from ...adapters.hermes.hermes_runtime import discover_runtime
            root, python = discover_runtime(Path(command[0]))
        target = Installation(root, python, args.profile, running_version=updates.package_version(source_dir))
        if asset_action is not None:
            from ...core.assets.asset_install import asset_command
            return asset_command(target, asset_action, asset_name, args.definition)
        if args.command == 'install' and args.inherit_default_model:
            from ...adapters.hermes.lifecycle import inherit_model
            return inherit_model(target)
        status = lifecycle(args.command, target)
        if args.command == 'doctor':
            import_module('.doctor_checks', __package__).report(target.home, target.name)
        return status
    except (LifecycleError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"evolis {args.command}: {exc}", file=sys.stderr)
        return 1


def _configuration_command(args, legacy, parser, source_dir, argv):
    if args.command == 'storage':
        return _import_storage(args, legacy, parser, source_dir, argv)
    try:
        return config_command.run(args, _profile_root(args, args.profile_parser))
    except ModuleNotFoundError as exc:
        return missing_dependency(parser, exc, source_dir, argv)


def _hermes_command(args, managed, parser: argparse.ArgumentParser, source_dir, argv):
    asset = _install_asset_options(args, managed)
    args.profile = profile = _managed_name(config_command.select_profile(args.profile), managed)
    configured = environment_value('HERMES_PYTHON', '')
    try:
        if source_dir is not None:
            config_command.require_source_dependencies()
        command, python = _hermes_launcher(configured, parser)
        if args.command != 'start':
            return _manage_installation(args, (command, python), (parser, source_dir), argv, asset)
        home = _named_profile_root(profile, command, managed, managed=True)
        settings = config_command.launcher_settings(home, profile)
        if settings.hermes_python and settings.hermes_python != configured:
            command, _ = _hermes_launcher(settings.hermes_python, parser)
            if _named_profile_root(profile, command, managed, managed=True) != home:
                parser.error('evolis.yaml Hermes runtime resolved a different Profile directory')
        from ...adapters.hermes.lifecycle import profile_drift
        for line in profile_drift(home, profile, updates.package_version(source_dir)):
            print(line, file=sys.stderr)
        code = launch_tui(command, profile, {'HERMES_TUI_DIR': settings.hermes_tui_dir}, None)
    except ModuleNotFoundError as exc:
        return missing_dependency(parser, exc, source_dir, argv)
    except (OSError, ValueError, RuntimeError) as exc:
        parser.error(f"cannot launch {'HERMES_PYTHON' if configured else 'Hermes'}: {exc}")
    except KeyboardInterrupt:
        return 130
    return code if code >= 0 else 128 - code


if __name__ == "__main__":
    sys.exit(main())
