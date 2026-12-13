#!/usr/bin/env python3
"""Emit a deterministic JSON inventory of Evolis's Python process boundaries."""
from __future__ import annotations

import argparse

import json
import subprocess
import sys

from collections import Counter
from pathlib import Path

if __package__:
    from . import cross_process_io as io_rule
else:
    import cross_process_io as io_rule

ROOT = Path(__file__).resolve().parent.parent



def resolve_commit(root: Path, ref: str) -> str:
    return subprocess.check_output(  # noqa: S603
        ['git', 'rev-parse', '--verify', '--end-of-options', f'{ref}^{{commit}}'],  # noqa: S607
        cwd=root, text=True,
    ).strip()


def document(sites: list[io_rule.Site], revision: str) -> dict:
    return {
        'schema': 'evolis.cross_process_inventory/v1',
        'source_root': str(io_rule.SOURCE),
        'revision': revision,
        'counts_by_transport': dict(Counter(site.transport for site in sites)),
        'sites': [site.record() for site in sorted(sites, key=lambda s: (s.path, s.line, s.api, s.kind))],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ref', help='Scan immutable committed source; default: current checkout')
    args = parser.parse_args()
    if args.ref:
        revision = resolve_commit(ROOT, args.ref)
        sites = io_rule.archived_sites(ROOT, revision)
    else:
        if __package__:
            from .architecture_guard import read_modules
        else:
            from architecture_guard import read_modules
        revision = 'working-tree'
        sites = [site for module in read_modules(ROOT).values()
                 for site in io_rule.scan_source(module.path, module.tree)]
    sys.stdout.write(json.dumps(document(sites, revision), sort_keys=True, indent=2) + '\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
