"""Offline CLI for the redacted trajectory Dataset."""

import sqlite3
import sys
from importlib import import_module

__all__ = ['add_parser']


def add_parser(actions, profile_root, missing_dependency):
    leaf = actions.add_parser('export-friction', help='Export redacted v1 observations to YAML on stdout',
                              description='Export a redacted YAML dataset. Review timing and sequences before sharing.')

    def run(args, parser, source_dir, argv):
        try:
            # Delay v1 dependencies so legacy commands and source bootstrap still work.
            exporter = import_module('evolis.core.trajectory.friction_export')
            storage = import_module('evolis.core.trajectory.v1_store')
        except ModuleNotFoundError as exc:
            return missing_dependency(parser, exc, source_dir, argv)

        try:
            root = profile_root(args, leaf)
            output = exporter.export_friction_yaml(storage.SQLiteTrajectoryStore.for_profile(root))
        except (OSError, sqlite3.Error, ValueError, RecursionError):
            # Do not echo paths, malformed record contents, or raw decoder exceptions.
            sys.stderr.write('evolis trajectory export-friction: invalid or unreadable records\n')
            return 1
        sys.stdout.write(output)
        return 0

    leaf.set_defaults(trajectory_handler=run)
    return leaf
