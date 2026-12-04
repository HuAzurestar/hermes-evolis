"""Argument definitions for Hermes Profile management commands."""

from pathlib import Path

from evolis.core.config.profile import DEFAULT_PROFILE

__all__ = ['management_parsers']


def management_parsers(commands):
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
    return start, management
