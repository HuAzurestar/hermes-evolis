"""Wire offline candidate export to the operator's local Profile vault."""

import re
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import closing, contextmanager
from importlib import import_module
from pathlib import Path

__all__ = ['add_parser']

_RUN_ID = re.compile(r'[0-9a-f]{32}')
_PROJECT = re.compile(r'[a-z0-9][a-z0-9_-]{0,63}')
_ERROR = 'evolis trajectory export-benchmark: candidate unavailable; no data exported\n'


def _credential_values(vault, root: Path, run_id: str, project: str | None) -> Iterator[str]:
    scopes = [('profile', None), ('run', run_id)]
    if project is not None:
        scopes.append(('project', project))
    # The vault does not fall back across scopes. Include overridden values too:
    # historical trajectory metadata can contain either version of a name.
    for scope, subject in scopes:
        for slot in vault.list_scoped_secrets(root, scope=scope, subject=subject):
            yield vault.read_scoped_secret(root, scope=scope, subject=subject, name=slot.name)


def _store(root: Path):
    storage = import_module('evolis.core.trajectory.v1_store')
    blobs = import_module('evolis.storage.blobs')
    database = import_module('evolis.storage.database')

    class ReadOnlyDatabase(database.Database):
        @contextmanager
        def connect(self):
            with closing(sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True)) as conn:
                yield conn

    path = root / 'evolis'
    if not (path / 'storage.sqlite3').is_file():
        raise ValueError('No trajectory database.')
    return storage.SQLiteTrajectoryStore(ReadOnlyDatabase(path / 'storage.sqlite3'), blobs.BlobStore(path / 'blobs'))


def _run(args, parser, source_dir, argv):
    leaf, profile_root, missing_dependency = args.benchmark_cli
    if not _RUN_ID.fullmatch(args.run_id) or (args.project is not None and not _PROJECT.fullmatch(args.project)):
        sys.stderr.write(_ERROR)
        return 1
    try:
        # Keep legacy launch and dependency bootstrap independent of v1 imports.
        exporter = import_module('evolis.core.assets.benchmark_export')
        vault = import_module('evolis.core.secrets.env_secrets')
        root = profile_root(args, leaf)
        output = exporter.export_benchmark_candidate(
            _store(root), args.run_id,
            credentials=_credential_values(vault, root, args.run_id, args.project),
        )
    except ModuleNotFoundError as exc:
        return missing_dependency(parser, exc, source_dir, argv)
    except Exception:
        # Storage, keyring, decryption and decoder errors may contain private data.
        sys.stderr.write(_ERROR)
        return 1
    sys.stdout.write(output)
    return 0


def add_parser(actions, profile_root, missing_dependency):
    leaf = actions.add_parser(
        'export-benchmark', help='Stage a double-redacted v1 Benchmark candidate on stdout',
        description='Export one v1 Run locally using the selected Profile vault. Review before sharing.',
    )
    leaf.add_argument('--run-id', required=True, help='32-character lowercase hexadecimal Evolis Run ID')
    leaf.add_argument('--project', help='Include this Run’s project vault scope (operator must verify ownership)')
    leaf.set_defaults(trajectory_handler=_run, benchmark_cli=(leaf, profile_root, missing_dependency))
    return leaf
