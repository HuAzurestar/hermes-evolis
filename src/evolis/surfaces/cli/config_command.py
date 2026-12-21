"""Profile configuration CLI, with no credential value in output."""
import json
import sys
from importlib import import_module
from pathlib import Path

from evolis.core.config.environment import environment_value, process_environment
from evolis.core.config.profile import DEFAULT_PROFILE

__all__ = ['add_parser', 'launcher_settings', 'require_source_dependencies', 'run', 'select_profile', 'storage_parser']


def select_profile(explicit):
    return explicit if explicit is not None else environment_value('EVOLIS_PROFILE', DEFAULT_PROFILE)


def require_source_dependencies():
    import_module('dotenv')
    import_module('ruamel.yaml')


def storage_parser(commands, profile_options):
    storage = commands.add_parser('storage', help='Manage the Evolis SQLite store')
    actions = storage.add_subparsers(dest='storage_action', required=True)
    legacy = actions.add_parser('import-runs', help='Copy legacy Run snapshots into SQLite')
    profile_options(legacy, required=True)
    return legacy


def launcher_settings(root, profile):
    config = import_module('evolis.core.config.snapshot')
    env = process_environment()
    # Empty legacy path overrides mean use the discovered launcher/default UI.
    env = {key: value for key, value in env.items() if value or key not in ('HERMES_PYTHON', 'HERMES_TUI_DIR')}
    cli = {'profile': profile}
    cli.update({field: None for key, field in (('HERMES_PYTHON', 'hermes_python'),
                ('HERMES_TUI_DIR', 'hermes_tui_dir')) if environment_value(key) == ''})
    return config.load_snapshot(root, env=env, cli=cli).settings


def add_parser(commands, profile_options):
    group = commands.add_parser('config', help='Inspect or migrate Evolis Profile configuration')
    actions = group.add_subparsers(dest='config_action', required=True)
    show = actions.add_parser('show', help='Show effective values and their sources; redact credentials')
    migrate = actions.add_parser('migrate', help='Convert legacy non-secret Profile settings')
    for action in (show, migrate):
        profile_options(action)
        action.set_defaults(profile_parser=action)
    migrate.add_argument('--dry-run', action='store_true', help='Validate and preview without writing files')
    migrate.add_argument('--env-file', type=Path, help='Explicit legacy .env path (default: Profile .env)')


def _show(args, root):
    config = import_module('evolis.core.config.snapshot')

    snapshot = config.load_snapshot(root, cli={'profile': args.profile} if args.profile else None)
    fields = {}
    for name, source in snapshot.sources.items():
        value = snapshot.settings
        for part in name.split('.'):
            value = getattr(value, part)
        fields[name] = {'value': value, 'source': source}
    # Only list well-known credential sources, never a value or fingerprint.
    secrets = {name: {'present': bool(environment_value(name))} for name in (
        'EVOLIS_SECRET_MASTER_KEY', 'MULTICA_TOKEN', 'EVOLIS_DASHBOARD_OPERATOR_PROXY_TOKEN',
    )}
    migration = import_module('evolis.core.config.migrate')
    return {'settings': fields, 'secrets': secrets, **migration.policy_sources(snapshot)}


def run(args, root):
    migration = import_module('evolis.core.config.migrate')
    try:
        if not root.is_dir():
            raise migration.MigrationError('Profile directory does not exist.')
        if args.config_action == 'show':
            result = _show(args, root)
        else:
            result = migration.migration_report(root, env_file=args.env_file, dry_run=args.dry_run)
    except migration.MigrationError as exc:
        sys.stderr.write(f'evolis config: {exc}\n')
        return 1
    except (OSError, ValueError):
        sys.stderr.write('evolis config: invalid or unreadable Profile configuration.\n')
        return 1
    sys.stdout.write(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False) + '\n')
    return 0
