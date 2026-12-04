"""Installable entry point for the Evolis launcher."""

import argparse
from functools import partial
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from ...adapters.hermes.child_env import generic_child_env
from ..dashboard.dashboard import DEFAULT_PORT, serve
from ...core.config.profile import DEFAULT_PROFILE, is_managed, valid_name, validate_managed_name

RUN_CONTROL = ("stop", "resume", "takeover", "unblock", "abort-wait", "cancel")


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
    profile = DEFAULT_PROFILE if args.profile is None else args.profile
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
        from .bootstrap import retry_source
        try:
            code = retry_source(source_dir, argv)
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
    env = dict(os.environ)
    env['EVOLIS_LAUNCHER_ENV_FILE'] = str(env_file.resolve())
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


def _offline_query(args, parser, source_dir, argv):
    try:
        from ...core.query import Queries, QueryNotFound
        from ...core.workflow import WorkflowLoadError, WorkflowNotFoundError
    except ModuleNotFoundError as exc:
        return missing_dependency(parser, exc, source_dir, argv)

    queries = Queries(args.profile_root)
    action = getattr(args, "query_action", "")
    name = (args.command + " " + action).strip()
    method = name.replace(" ", "_")
    parameters = [getattr(args, key) for key in ("workflow_id", "run_id", "task_name") if hasattr(args, key)]
    legacy = method == "run_show" and not args.json
    try:
        result = getattr(queries, "run_snapshot" if legacy else method)(*parameters)
    except (QueryNotFound, WorkflowNotFoundError) as exc:
        print(f"evolis {name}: {exc}", file=sys.stderr)
        return 1 if legacy else 3
    except WorkflowLoadError as exc:
        print(f"evolis {name}: invalid workflow definition: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"evolis {name}: could not read records: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=None if args.json else 2))
    return 0


def _trajectory_options(commands, query_options):
    group = commands.add_parser('trajectory', help='Query recorded Profile trajectories offline')
    sub = group.add_subparsers(dest='trajectory_action', required=True)
    timeline = sub.add_parser('timeline', parents=[query_options], help='Show events in chronological order')
    stats = sub.add_parser('stats', parents=[query_options], help='Summarize outcomes and model usage')
    annotate = sub.add_parser('annotate', parents=[query_options], help='Record a structured manual outcome')
    export = sub.add_parser('export-case', aliases=['export'], parents=[query_options],
                            help='Export a structure-only benchmark to stdout')
    compare = sub.add_parser('compare', parents=[query_options], help='Compare two local benchmark artifacts')
    for leaf in (timeline, stats, annotate, export):
        _profile_options(leaf)
        leaf.set_defaults(profile_parser=leaf)
    for leaf in (timeline, stats, export):
        leaf.add_argument('--start', help='Inclusive ISO 8601 timestamp with timezone')
        leaf.add_argument('--end', help='Exclusive ISO 8601 timestamp with timezone')
    for leaf in (timeline, stats):
        for field in ('event_id', 'trajectory_id', 'run_id', 'session_id', 'turn_id', 'track', 'kind',
                      'workflow', 'task', 'prompt', 'skill', 'tool', 'outcome', 'error_kind',
                      'provider', 'model', 'agent_runtime', 'claim_id', 'tool_call_id', 'api_request_id'):
            leaf.add_argument('--' + field.replace('_', '-'), help=f'Filter by exact {field}')
    timeline.add_argument('--raw', action='store_true',
                          help='Include stored redacted payloads in JSON (may contain sensitive text)')
    stats.add_argument('--outcome-kind', required=True, help='Single terminal event kind for outcome rates')
    stats.add_argument('--group-by', action='append', default=[], metavar='DIMENSION',
                       help='Group by an event dimension such as run_id or model (repeatable)')
    for leaf in (stats, export):
        leaf.add_argument('--pricing', type=Path, metavar='FILE',
                          help='Local JSON with a rates array (provider, model, and four billable token rates '
                               'in USD per million) and optional usd_to_cny')
    annotate.add_argument('--run-id', required=True)
    annotate.add_argument('--task', help='Observed Task name or full fingerprint; defaults to Run scope')
    annotate.add_argument('--outcome', choices=('ok', 'error', 'denied', 'blocked', 'interrupted'))
    annotate.add_argument('--outcome-label', choices=('pass', 'ui_quality', 'prompt_drift', 'guide_mismatch', 'env_failure'))
    annotate.add_argument('--note', help='Local attribution note; not included in benchmark exports')
    annotate.add_argument('--author', help='Local annotator label; not included in benchmark exports')
    export.add_argument('case_run_id', nargs='?', metavar='run_id')
    export.add_argument('--run-id', help='Limit selection to one observed Run')
    export.add_argument('--selection', choices=('run', 'failed', 'rework'), default='run')
    export.add_argument('--outcome-kind', default='task.checkout',
                        choices=('task.checkout', 'task_tool.finished', 'turn.finished', 'tool.finished',
                                 'session.finished'))
    compare.add_argument('before', type=Path, metavar='BEFORE.json')
    compare.add_argument('after', type=Path, metavar='AFTER.json')


def _trajectory_pricing(path, pricing_class):
    from decimal import Decimal
    spec = json.loads(path.expanduser().read_text(encoding='utf-8'), parse_float=Decimal)
    if (not isinstance(spec, dict) or set(spec) - {'rates', 'usd_to_cny'} or
            not isinstance(spec.get('rates'), list)):
        raise ValueError('pricing needs a rates array and optional usd_to_cny')
    rates = {}
    for row in spec['rates']:
        if not isinstance(row, dict) or not all(isinstance(row.get(key), str) and row[key].strip()
                                                for key in ('provider', 'model')):
            raise ValueError('each pricing row needs a provider and model')
        pair = (row['provider'], row['model'])
        if pair in rates:
            raise ValueError('duplicate provider/model in pricing rates')
        rates[pair] = {key: value for key, value in row.items() if key not in ('provider', 'model')}
    return pricing_class(rates, usd_to_cny=spec.get('usd_to_cny'))


def _trajectory_window(args, leaf: argparse.ArgumentParser, parse_time):
    try:
        start, end = (parse_time(value) if value is not None else None for value in (args.start, args.end))
    except (ValueError, OverflowError) as exc:
        leaf.error(f'invalid --start/--end: {exc}')
    if start is not None and end is not None and start > end:
        leaf.error('--start must not be after --end')
    return start, end


def _trajectory_query(args, parser, source_dir, argv):
    import sqlite3
    from decimal import DecimalException
    try:
        from ...core.trajectory.trajectory import INDEX_DIMENSIONS, OUTCOMES, TRACKS, TrajectoryStore, _time
        from ...core.trajectory.trajectory_stats import Pricing, summarize
    except ModuleNotFoundError as exc:
        return missing_dependency(parser, exc, source_dir, argv)

    action = args.trajectory_action
    if action in ('annotate', 'export-case', 'export', 'compare'):
        return _trajectory_rsi(args, TrajectoryStore, Pricing, _time)

    leaf: argparse.ArgumentParser = args.profile_parser
    filters = {key: getattr(args, key) for key in (*INDEX_DIMENSIONS, 'event_id') if getattr(args, key, None) is not None}
    for key, choices in (('track', TRACKS), ('outcome', OUTCOMES)):
        if key in filters and filters[key] not in choices:
            leaf.error(f'--{key} must be one of: {", ".join(sorted(choices))}')
    start, end = _trajectory_window(args, leaf, _time)
    if action == 'stats':
        if not args.outcome_kind.strip():
            leaf.error('--outcome-kind must not be empty')
        if set(args.group_by) - set(INDEX_DIMENSIONS) or len(set(args.group_by)) != len(args.group_by):
            leaf.error(f'--group-by requires unique dimensions: {", ".join(INDEX_DIMENSIONS)}')

    store = TrajectoryStore(_profile_root(args, leaf))
    try:
        events = store.events(start=start, end=end, **filters)
        if action == 'stats':
            pricing = _trajectory_pricing(args.pricing, Pricing) if args.pricing is not None else None
            result = summarize(events, outcome_kind=args.outcome_kind, group_by=args.group_by, pricing=pricing,
                               resolve_payload=store.resolve_payload)
        else:
            rows = []
            for event in events:
                row = {key: value for key, value in event.items() if key not in ('payload', 'payload_ref')}
                if args.raw:
                    row['payload'] = store.resolve_payload(event)
                rows.append(row)
            if not (args.json or args.raw):
                if not rows:
                    print('No trajectory events matched.')
                for event in rows:
                    tags = ' '.join(f'{key}={event[key]}' for key in ('tool', 'model', 'run_id') if event.get(key))
                    fields = (*(event.get(key) for key in ('observed_at', 'track', 'kind', 'outcome',
                                                         'event_id', 'summary')), tags or None)
                    print('\t'.join('-' if value is None else value if value.isprintable() else json.dumps(value)
                                    for value in fields))
                return 0
            result = {'events': rows}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error, DecimalException) as exc:
        print(f'evolis trajectory {action}: could not read records: {exc}', file=sys.stderr)
        return 1
    print(json.dumps({'schema': f'evolis.query.trajectory_{action}/v1', **result},
                     indent=None if args.json else 2))
    return 0


def _trajectory_rsi(args, store_class, pricing_class, parse_time):
    import sqlite3
    from decimal import DecimalException
    from ...core.trajectory.trajectory_rsi import AnnotationError, annotate, annotations, compare_benchmarks, export_benchmark

    action = args.trajectory_action
    try:
        if action == 'compare':
            def load(path):
                return json.loads(path.expanduser().read_text(encoding='utf-8'))
            result = compare_benchmarks(load(args.before), load(args.after))
        else:
            leaf = args.profile_parser
            root = _profile_root(args, leaf)
            store = store_class(root)
            if action == 'annotate':
                if args.outcome is not None or args.outcome_label is not None:
                    event_id = annotate(store, run_id=args.run_id, outcome=args.outcome, task=args.task,
                                        label=args.outcome_label, note=args.note, author=args.author)
                    result = {'schema': 'evolis.query.trajectory_annotation/v1', 'event_id': event_id}
                else:
                    if args.note is not None or args.author is not None:
                        raise AnnotationError('a note or author requires an outcome or outcome label')
                    result = {'schema': 'evolis.query.trajectory_annotations/v1',
                              'annotations': annotations(store, run_id=args.run_id, task=args.task)}
            else:
                import re
                from ...core.run_store import RunStore
                start, end = _trajectory_window(args, leaf, parse_time)
                runs = RunStore(root)

                def base_sha(run_id):
                    if re.fullmatch(r'[0-9a-f]{32}', run_id):
                        try:
                            return (runs.read(run_id).get('workspace') or {}).get('base_sha')
                        except FileNotFoundError:
                            pass  # Imported or historical trajectory without its Run snapshot.
                    return None

                if args.case_run_id and args.run_id and args.case_run_id != args.run_id:
                    raise AnnotationError('positional Run ID and --run-id must match')
                requested_run = args.case_run_id or args.run_id
                filters = {'run_id': requested_run} if requested_run is not None else {}
                pricing = _trajectory_pricing(args.pricing, pricing_class) if args.pricing is not None else None
                result = export_benchmark(store.events(start=start, end=end, **filters),
                                          selection=args.selection, outcome_kind=args.outcome_kind, pricing=pricing,
                                          resolve_payload=store.resolve_payload, base_sha=base_sha)
        output = json.dumps(result, indent=None if args.json else 2, allow_nan=False)
    except AnnotationError as exc:
        print(f'evolis trajectory {action}: {exc}', file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error, DecimalException,
            OverflowError, RecursionError):
        # Inputs and decoder/OS exceptions may include local paths or private labels.
        print(f'evolis trajectory {action}: invalid or unreadable records', file=sys.stderr)
        return 1
    print(output)
    return 0


def _execution_command(args, parser, source_dir, argv):
    action = args.query_action
    try:
        from ...core.run_store import RunStore

        if action == 'cancel':
            from ...core.run_cancel import cancel_run
            result = cancel_run(args.profile_root, args.run_id, reason=args.reason,
                                prune_worktree=args.prune_worktree)
        elif action == 'takeover':
            from ...core.session_binding import SessionBinding
            result = SessionBinding(args.profile_root).takeover(
                args.run_id, args.session_id, expected_revision=args.expected_revision)
        elif action == 'unblock':
            result = RunStore(args.profile_root).unblock(args.run_id, args.task_name,
                                                        expected_revision=args.expected_revision)
        elif action == 'abort-wait':
            result = RunStore(args.profile_root).abort_wait(args.run_id, args.task_name, args.operation_id,
                                                            expected_revision=args.expected_revision, reason=args.reason)
        else:
            store = RunStore(args.profile_root)
            with store.binding_lock():
                result = store.set_execution(args.run_id, allowed=action == 'resume')
    except ModuleNotFoundError as exc:
        return missing_dependency(parser, exc, source_dir, argv)
    except FileNotFoundError as exc:
        print(f"evolis run {action}: {exc}", file=sys.stderr)
        return 3
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"evolis run {action}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=None if args.json else 2))
    return 0


def main(argv: list[str] | None = None, *, source_dir: Path | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    parser = argparse.ArgumentParser(prog="evolis", description="Launch Hermes for Evolis.")
    from ...adapters.hermes.updates import package_version
    version = f'evolis {package_version(source_dir)}' if '--version' in argv else 'evolis'
    parser.add_argument('--version', action='version', version=version)
    commands = parser.add_subparsers(dest="command", required=True)
    updater = commands.add_parser('update', help='Update the uv-managed CLI to a published release')
    updater.add_argument('--channel', choices=('stable', 'preview', 'test'), default='stable',
                         help='Release channel (default: stable)')
    updater.add_argument('--check', action='store_true', help='Show the channel version without installing')
    start = commands.add_parser("start", help="Open the Hermes TUI with an existing profile")
    start.add_argument("--profile", default=DEFAULT_PROFILE,
                       help=f"Managed Evolis profile (default: {DEFAULT_PROFILE})")
    management = {
        'install': commands.add_parser("install", help="Install or repair an Evolis profile"),
        'doctor': commands.add_parser("doctor", help="Inspect the Evolis installation without changing it"),
        'uninstall': commands.add_parser("uninstall", help="Unregister Evolis and retain profile data"),
    }
    for command_parser in management.values():
        command_parser.add_argument("--profile", default=DEFAULT_PROFILE,
                                    help=f"Target Evolis profile (default: {DEFAULT_PROFILE})")
    asset_actions = management['install'].add_mutually_exclusive_group()
    asset_actions.add_argument('--list-assets', dest='asset_action', action='store_const', const='list',
                               help='List available and installed Workflow/Task assets and their versions')
    for action, description in (
        ('preview', 'Preview a bundled Workflow, its dependencies and conflicts'),
        ('add', 'Install a bundled Workflow and its Task dependencies'),
        ('upgrade', 'Upgrade an installed, unedited bundled Workflow'),
        ('configure', 'Apply an explicit Workflow YAML without replacing shared Tasks'),
        ('remove', 'Remove a managed Workflow; retain referenced or edited Tasks'),
    ):
        asset_actions.add_argument(f'--{action}-asset', metavar='WORKFLOW', help=description)
    management['install'].add_argument('--definition', type=Path, metavar='YAML',
                                       help='Replacement definition for --configure-asset only')
    management['install'].add_argument('--inherit-default-model', action='store_true',
                                       help='Seed only provider and model from default if the target has no model')
    dashboard = commands.add_parser("dashboard", help="Browse local Run records and Hook requests")
    dashboard.add_argument("--port", type=int, default=DEFAULT_PORT,
                           help=f"Local port (default: {DEFAULT_PORT}; 0 selects a free port)")
    dashboard_modes = dashboard.add_mutually_exclusive_group()
    dashboard.add_argument('--pricing', type=Path, help='Offline trajectory pricing JSON for Dashboard Insights')
    dashboard_modes.add_argument("--profile", help="Deprecated (removed in v0.5) and ignored; choose a Profile in the Dashboard")
    dashboard_modes.add_argument("--profile-root", type=Path, help="Offline mode for a specific Profile directory")
    dashboard_modes.add_argument("--hooks-only", action="store_true", help="Show Hook requests without opening a Profile")
    dashboard.add_argument("--platform-preview", action="store_true",
                           help="Deprecated (removed in v0.5) and ignored; the workflow console is on by default")
    dashboard.add_argument("--preview-profile-root", action="append", type=Path, default=[],
                           help="Additional directory selectable in an explicit --profile-root preview (repeatable)")
    dashboard.add_argument('--preview-config', type=Path, help='Read an explicit remote-preview JSON configuration')
    dashboard.add_argument('--public-origin', help='HTTPS origin of the dedicated tailnet preview')
    dashboard.add_argument('--base-path', help='Optional mount prefix, for example /preview/qa')
    dashboard.add_argument('--allow-tailscale-user', action='append', default=[], metavar='LOGIN',
                           help='Allow an exact Tailscale login in remote preview (repeatable)')
    dashboard.add_argument('--tailscale-serve', action='store_true', help='Own a temporary foreground Tailscale Serve mapping')
    dashboard.add_argument('--tailscale-direct', action='store_true', help='Serve HTTPS on the local tailnet IPv4 address without a proxy')
    query_options = argparse.ArgumentParser(add_help=False)
    query_options.add_argument("--json", action="store_true", help="Print the versioned JSON read model")
    for name, actions in (("workflow", ("list", "show")), ("run", ("list", "show", *RUN_CONTROL)), ("task", ("show",))):
        group = commands.add_parser(name, help=("Query or control Runs" if name == "run" else
                                                f"Query {name} records offline"))
        sub = group.add_subparsers(dest="query_action", required=True)
        for action in actions:
            leaf = sub.add_parser(action, parents=[query_options])
            _profile_options(leaf, required=action in RUN_CONTROL)
            leaf.set_defaults(profile_parser=leaf)
            if action == "show" or action in RUN_CONTROL:
                leaf.add_argument("workflow_id" if name == "workflow" else "run_id")
                if name == "task" or action in ("unblock", "abort-wait"):
                    leaf.add_argument("task_name")
            if action == "takeover":
                leaf.add_argument("--session-id", required=True, help="Target main Hermes Session ID")
            if action == "abort-wait":
                leaf.description = "Abort a local Q wait; does not cancel the child or provider operation."
                leaf.add_argument("--operation-id", required=True, help="Exact active wait operation ID")
                leaf.add_argument("--reason", required=True, help="Short reason recorded in the Run timeline; do not include secrets")
            if action == "cancel":
                leaf.description = "Permanently cancel local Run execution; does not interrupt live tools or cancel remote work."
                leaf.add_argument("--reason", help="Short reason recorded in the Run timeline; do not include secrets")
                leaf.add_argument("--prune-worktree", action="store_true",
                                  help="Try to remove the clean Run worktree; first stop any external writers")
            if action in ("takeover", "unblock", "abort-wait"):
                leaf.add_argument("--expected-revision", required=True, type=int, help="Run revision read before changing it")
    events = commands.add_parser("events", parents=[query_options], help="Read the committed Run timeline")
    _profile_options(events)
    events.set_defaults(profile_parser=events)
    events.add_argument("run_id")
    events.add_argument("--task", dest="task_name", help="Filter by exact Task name")
    _trajectory_options(commands, query_options)
    storage = commands.add_parser('storage', help='Manage the Evolis SQLite store')
    storage_actions = storage.add_subparsers(dest='storage_action', required=True)
    legacy_runs = storage_actions.add_parser('import-runs', help='Copy legacy Run snapshots into SQLite')
    _profile_options(legacy_runs, required=True)
    args = parser.parse_args(argv)

    if args.command == 'storage':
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

    if args.command == 'update':
        from ...adapters.hermes.updates import UpdateError, update
        try:
            return update(args.channel, check=args.check, source_dir=source_dir)
        except ModuleNotFoundError as exc:
            return missing_dependency(parser, exc, source_dir, argv)
        except UpdateError as exc:
            print(f'evolis update: {exc}', file=sys.stderr)
            return 1

    asset_action = asset_name = None
    if args.command == 'install':
        asset_action = args.asset_action
        for action in ('preview', 'add', 'upgrade', 'configure', 'remove'):
            if (name := getattr(args, f'{action}_asset')) is not None:
                asset_action, asset_name = action, name
        if (asset_action == 'configure') != (args.definition is not None):
            management['install'].error('--definition and --configure-asset must be supplied together')
        if asset_action is not None and args.inherit_default_model:
            management['install'].error('--inherit-default-model is for Profile install, not asset operations')

    if args.command == 'trajectory':
        return _trajectory_query(args, parser, source_dir, argv)

    if args.command in {"workflow", "run", "task", "events"}:
        args.profile_root = _profile_root(args, args.profile_parser)
        if args.command == "run" and args.query_action in RUN_CONTROL:
            return _execution_command(args, parser, source_dir, argv)
        return _offline_query(args, parser, source_dir, argv)

    if args.command == "dashboard":
        if not 0 <= args.port <= 65535:
            dashboard.error("--port must be between 0 and 65535")
        if args.profile is not None:
            print('Warning: dashboard --profile is ignored and will be removed in v0.5; '
                  'choose a Profile in the Dashboard.', file=sys.stderr)
        if args.platform_preview:
            print('Warning: dashboard --platform-preview is ignored and will be removed in v0.5; '
                  'the workflow console is on by default in Profile mode.', file=sys.stderr)
        if args.preview_profile_root and args.profile_root is None:
            dashboard.error("--preview-profile-root requires --profile-root")
        try:
            if (args.preview_config or args.public_origin is not None or args.base_path is not None
                    or args.allow_tailscale_user or args.tailscale_serve or args.tailscale_direct):
                from ..dashboard.preview_serve import ensure_fixture_root, load_preview_config, serve_remote_preview
                if args.profile_root is None or args.preview_profile_root:
                    dashboard.error('remote preview requires one disposable --profile-root')
                data_root, _ = _dashboard_homes()
                active = os.environ.get('HERMES_HOME')
                root = ensure_fixture_root(args.profile_root, data_root, *([active] if active else []),
                                           scratch=Path(active).resolve() / 'cache' / 'scratch' if active else None)
                cfg = load_preview_config(args.preview_config) if args.preview_config else {}
                origin = args.public_origin if args.public_origin is not None else cfg.get('public_origin')
                base = args.base_path if args.base_path is not None else cfg.get('base_path', '')
                users = args.allow_tailscale_user or cfg.get('allow_tailscale_users', [])
                via_serve = args.tailscale_serve or cfg.get('tailscale_serve', False)
                direct = args.tailscale_direct or cfg.get('tailscale_direct', False)
                if not origin or not users or via_serve == direct:
                    dashboard.error('remote preview requires public_origin, allowed Tailscale logins and exactly one transport')
                serve_remote_preview(root, args.port, origin, base, users, direct=direct)
                return 0
            dashboard_serve = serve if source_dir is None else partial(serve, running_version=package_version(source_dir))
            if args.pricing is not None:
                from ...core.trajectory.trajectory_stats import Pricing
                dashboard_serve = partial(dashboard_serve, pricing=_trajectory_pricing(args.pricing, Pricing))
            if args.hooks_only:
                dashboard_serve(args.port, None)
            elif args.profile_root is not None:
                dashboard_serve(args.port, args.profile_root.expanduser(),
                                platform_preview=True, preview_roots=args.preview_profile_root)
            else:
                root, initial = _dashboard_homes()
                dashboard_serve(args.port, data_root=root, initial_profile=initial)
        except ModuleNotFoundError as exc:
            return missing_dependency(parser, exc, source_dir, argv)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            dashboard.error(f"cannot run dashboard: {exc}")
        except KeyboardInterrupt:
            return 0
        return 0

    env_file = Path.cwd() / ".env"
    try:
        from dotenv import dotenv_values
        settings = dotenv_values(env_file, encoding="utf-8-sig", interpolate=False)
        if env_file.is_file():
            from ...core.config.legacy_env import warn_legacy_env
            warn_legacy_env()
    except ModuleNotFoundError as exc:
        return missing_dependency(parser, exc, source_dir, argv)
    except (OSError, UnicodeError) as exc:
        parser.error(f"cannot read .env: {exc}")

    profile = args.profile
    _managed_name(profile, start if args.command == "start" else management[args.command])

    configured = os.environ.get("HERMES_PYTHON", settings.get("HERMES_PYTHON") or "")
    try:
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
        if args.command != "start":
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
                target = Installation(root, python, profile, running_version=package_version(source_dir))
                if asset_action is not None:
                    from ...core.assets.asset_install import asset_command
                    return asset_command(target, asset_action, asset_name, args.definition)
                if args.command == 'install' and args.inherit_default_model:
                    from ...adapters.hermes.lifecycle import inherit_model
                    return inherit_model(target)
                return lifecycle(args.command, target)
            except (LifecycleError, OSError, ValueError, subprocess.SubprocessError) as exc:
                print(f"evolis {args.command}: {exc}", file=sys.stderr)
                return 1
        home = _named_profile_root(profile, command, start, managed=True)
        try:
            from ...adapters.hermes.lifecycle import profile_drift
        except ModuleNotFoundError as exc:
            return missing_dependency(parser, exc, source_dir, argv)
        for line in profile_drift(home, profile, package_version(source_dir)):
            print(line, file=sys.stderr)
        code = launch_tui(command, profile, settings, env_file)
    except (OSError, ValueError, RuntimeError) as exc:
        parser.error(f"cannot launch {'HERMES_PYTHON' if configured else 'Hermes'}: {exc}")
    except KeyboardInterrupt:
        return 130
    return code if code >= 0 else 128 - code


if __name__ == "__main__":
    sys.exit(main())
