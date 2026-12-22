#!/usr/bin/env python3
"""Check Evolis source architecture without importing application modules."""

from __future__ import annotations

import argparse
import ast
import configparser

import json
import os
import subprocess
import sys
import tokenize
import zipfile
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from importlib.util import resolve_name
from pathlib import Path

if __package__:
    from . import cross_process_io
else:
    import cross_process_io

ROOT = Path(__file__).resolve().parent.parent
SOURCE = Path('src/evolis')
BASELINE = 'scripts/architecture_baseline.json'
LINTER = '.importlinter'
MAX_LINES = 500
CLI_FORWARD = 'if __name__ == "__main__":\n    raise SystemExit(_implementation.main())'
LAYERS = (
    ('core', 'ports', 'contracts', 'storage', 'assets'),
    ('connectors',),
    ('workflows', 'train'),
    ('adapters', '_plugin'),
    ('surfaces',),
)
LAYER_BY_PACKAGE = {name: rank for rank, names in enumerate(LAYERS, 1) for name in names}


@dataclass(frozen=True)
class Module:
    name: str
    path: str
    package: str
    tree: ast.Module
    lines: int


@dataclass(frozen=True)
class Import:
    target: str
    member: str | None
    line: int


@dataclass
class Findings:
    reverse: dict[str, str] = field(default_factory=dict)
    private: dict[str, str] = field(default_factory=dict)
    private_counts: Counter[str] = field(default_factory=Counter)
    missing_all: dict[str, str] = field(default_factory=dict)
    oversized: dict[str, int] = field(default_factory=dict)
    underscore_paths: dict[str, str] = field(default_factory=dict)
    invalid: list[str] = field(default_factory=list)
    reverse_sites: int = 0
    private_sites: int = 0
    linter_edges: set[str] = field(default_factory=set)
    io_sites: list[cross_process_io.Site] = field(default_factory=list)

    def baseline(self) -> dict:
        return {
            'reverse_imports': sorted(self.reverse),
            'private_imports': sorted(self.private),
            'missing_all': sorted(self.missing_all),
            'oversized_files': dict(sorted(self.oversized.items())),
            'underscore_paths': sorted(self.underscore_paths),
            'cross_process_io': sorted(cross_process_io.baseline(self.io_sites)),
        }


def read_modules(root: Path) -> dict[str, Module]:
    modules = {}
    source_root = root / SOURCE
    if source_root.is_symlink() or source_root.parent.is_symlink():
        raise ValueError(f'{SOURCE}: symlinked production source root')
    for path in sorted(source_root.rglob('*')):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            raise ValueError(f'{relative}: symlink in production source tree')
        if path.suffix != '.py' or not path.is_file():
            continue
        parts = path.relative_to(root / SOURCE.parent).with_suffix('').parts
        is_package = parts[-1] == '__init__'
        name = '.'.join(parts[:-1] if is_package else parts)
        package = name if is_package else name.rpartition('.')[0]
        with tokenize.open(path) as stream:
            source = stream.read()
        if name in modules:
            raise ValueError(f'{relative}: duplicate module {name}')
        modules[name] = Module(name, relative, package, ast.parse(source, relative), len(source.splitlines()))
    if 'evolis' not in modules:
        raise ValueError(f'{SOURCE}/__init__.py is missing')
    return modules


def imports(module: Module, modules: dict[str, Module]) -> Iterator[Import]:
    for node in ast.walk(module.tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield Import(alias.name, None, node.lineno)
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name('.' * node.level + (node.module or ''), module.package)
            # A from-list can name a real submodule or a member of the base.
            for alias in node.names:
                child = f'{base}.{alias.name}'
                if child in modules:
                    yield Import(child, None, node.lineno)
                else:
                    yield Import(base, alias.name, node.lineno)


def same_ast(node: ast.AST, source: str) -> bool:
    return ast.dump(node) == ast.dump(ast.parse(source).body[0])


def shim_target(module: Module, modules: dict[str, Module]) -> str | None:
    """Recognize only the old sys.modules forwarder shape, not arbitrary re-exports."""
    body = module.tree.body[int(ast.get_docstring(module.tree) is not None):]
    if len(body) not in (3, 4):
        return None
    sys_import, forward, *entry_point, replace_module = body
    if not (same_ast(sys_import, 'import sys')
            and same_ast(replace_module, 'sys.modules[__name__] = _implementation')):
        return None
    if entry_point and not same_ast(entry_point[0], CLI_FORWARD):
        return None
    if not isinstance(forward, ast.ImportFrom) or len(forward.names) != 1:
        return None
    alias = forward.names[0]
    if alias.asname != '_implementation' or alias.name != module.name.rsplit('.', 1)[-1]:
        return None
    base = resolve_name('.' * forward.level + (forward.module or ''), module.package)
    target = f'{base}.{alias.name}'
    return target if target in modules and layer(target) else None


def layer(name: str) -> int:
    if name == 'evolis.gateway' or name.startswith('evolis.gateway.'):
        return 1  # AST-only boundary; keep the existing import-linter contract unchanged.
    return LAYER_BY_PACKAGE.get(name.split('.')[1], 0) if name.startswith('evolis.') else 0


def bound_names(node: ast.stmt) -> set[str]:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return {node.name}
    if isinstance(node, (ast.Assign, ast.AnnAssign)):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        return {
            child.id for target in targets for child in ast.walk(target)
            if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store)
        }
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        return {alias.name for alias in node.names if alias.asname == alias.name}
    # Python 3.12's `type Name = ...` statement (the guard also runs on 3.10).
    if type(node).__name__ == 'TypeAlias' and isinstance(name := getattr(node, 'name', None), ast.Name):
        return {name.id}
    return set()


def check_underscore_paths(module: Module, found: Findings) -> None:
    path = Path(module.path)
    for part in (path, *path.parents):
        if part == SOURCE:
            break
        name = part.stem if part == path else part.name
        if name.startswith('_') and not (part == path and name in {'__init__', '__main__'}):
            key = part.as_posix()
            found.underscore_paths[key] = f'{key}: underscore-prefixed module or package name'


def check_module(module: Module, found: Findings) -> None:
    check_underscore_paths(module, found)
    if module.lines > MAX_LINES:
        found.oversized[module.path] = module.lines
    has_public = any(not name.startswith('_') for stmt in module.tree.body for name in bound_names(stmt))
    declares_all = any(isinstance(stmt, (ast.Assign, ast.AnnAssign)) and stmt.value is not None
                       and '__all__' in bound_names(stmt) for stmt in module.tree.body)
    if has_public and not declares_all:
        found.missing_all[module.path] = f'{module.path}: public definitions/re-exports need a module-level __all__'


def check_imports(module: Module, modules: dict[str, Module], shims: dict[str, str], found: Findings) -> None:
    name = module.name
    for edge in imports(module, modules):
        target = shims.get(edge.target, edge.target)
        where = f'{module.path}:{edge.line}'
        if layer(target) > layer(name):
            key = f'{name} -> {target}'
            found.reverse.setdefault(key, f'{where}: reverse import {key}')
            found.reverse_sites += 1
            found.linter_edges.add(f'{name} -> {edge.target}')
        private_module = any(part.startswith('_') for part in target.split('.')[2:])
        if layer(target) and target != name and (private_module or (edge.member or '').startswith('_')):
            key = f'{name} -> {target}' + (f':{edge.member}' if edge.member else '')
            found.private_counts[key] += 1
            occurrence = found.private_counts[key]
            identity = key if occurrence == 1 else f'{key} #{occurrence}'
            found.private[identity] = f'{where}: cross-module private import {identity}'
            found.private_sites += 1


def check_other_sizes(root: Path, found: Findings) -> None:
    # Include tracked and new, non-ignored Python files, without counting local
    # virtualenvs/build artifacts. The non-Git path also supports source exports.
    if (root / '.git').exists():
        names = git(root, 'ls-files', '-z', '--cached', '--others', '--exclude-standard', '--', '*.py')
        paths = (Path(name) for name in names.split('\0') if name)
    else:
        paths = (path.relative_to(root) for path in root.rglob('*.py'))
    for path in paths:
        if not path.is_relative_to(SOURCE) and (root / path).is_file():
            with tokenize.open(root / path) as stream:
                lines = len(stream.read().splitlines())
            if lines > MAX_LINES:
                found.oversized[path.as_posix()] = lines


def scan(root: Path) -> Findings:
    modules = read_modules(root)
    found = Findings()
    shims = {}
    for name, module in modules.items():
        check_module(module, found)
        found.io_sites.extend(cross_process_io.scan_source(module.path, module.tree))
        if name == 'evolis':
            if module.tree.body[int(ast.get_docstring(module.tree) is not None):]:
                found.invalid.append(f'{module.path}: keep the root package initializer inert')
        elif not layer(name):
            target = shim_target(module, modules) if name.count('.') == 1 else None
            if target:
                shims[name] = target
            else:
                found.invalid.append(f'{module.path}: implementation must live in one of the five layers')
    for name, module in modules.items():
        if layer(name):
            check_imports(module, modules, shims, found)
    check_other_sizes(root, found)
    return found


def load_baseline(text: str, *, legacy: bool = False) -> dict:
    baseline = json.loads(text)
    lists = ('reverse_imports', 'private_imports', 'missing_all', 'underscore_paths', 'cross_process_io')
    if legacy and isinstance(baseline, dict):
        baseline.setdefault('underscore_paths', [])
        baseline.setdefault('cross_process_io', [])
    if not isinstance(baseline, dict) or baseline.keys() != {*lists, 'oversized_files'}:
        raise ValueError('invalid architecture baseline keys')
    for key in lists:
        entries = baseline[key]
        if (not isinstance(entries, list) or not all(isinstance(e, str) and e.strip() for e in entries)
                or len(entries) != len(set(entries))):
            raise ValueError(f'invalid architecture baseline entries: {key}')
    sizes = baseline['oversized_files']
    if not isinstance(sizes, dict) or any(type(n) is not int or n <= MAX_LINES for n in sizes.values()):
        raise ValueError('oversized_files must map paths to integer line ceilings above 500')
    return baseline


def check_current(found: Findings, baseline: dict) -> list[str]:
    errors = list(found.invalid)
    errors.extend(f'{site.path}:{site.line}: cross_process_io {site.kind} {site.api}'
                  for site in found.io_sites if site.hard)
    for key, actual in (('reverse_imports', found.reverse), ('private_imports', found.private),
                        ('missing_all', found.missing_all), ('underscore_paths', found.underscore_paths),
                        ('cross_process_io', cross_process_io.baseline(found.io_sites))):
        allowed = set(baseline[key])
        errors.extend(actual[name] for name in sorted(actual.keys() - allowed))
        errors.extend(f'{key}: remove stale baseline entry {name}' for name in sorted(allowed - actual.keys()))
    for path in sorted(found.oversized.keys() | baseline['oversized_files'].keys()):
        current = found.oversized.get(path)
        ceiling = baseline['oversized_files'].get(path, MAX_LINES)
        if current is None:
            errors.append(f'{path}: remove stale oversized baseline entry (now at most {MAX_LINES} lines or deleted)')
        elif current > ceiling:
            errors.append(f'{path}: {current} lines exceeds ceiling of {ceiling}')
        elif current < ceiling:
            errors.append(f'{path}: tighten oversized baseline from {ceiling} to {current} lines')
    return errors


def git(root: Path, *args: str) -> str:
    # Fixed executable and subcommands; args are passed directly, never to a shell.
    result = subprocess.run(  # noqa: S603
        ['git', *args], cwd=root, capture_output=True, text=True, encoding='utf-8', check=False,  # noqa: S607
    )
    if result.returncode:
        raise ValueError(result.stderr.strip() or f'git {args[0]} failed')
    return result.stdout


def git_file(root: Path, commit: str, path: str) -> str | None:
    if not git(root, 'ls-tree', '--full-tree', commit, '--', path).strip():
        return None
    return git(root, 'show', f'{commit}:{path}')


def literal_module(name: str) -> bool:
    return name.startswith('evolis.') and all(segment.isidentifier() for segment in name.split('.'))


def linter_settings(text: str) -> tuple[dict[str, str], set[str]]:
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(text)
    if parser.defaults() or dict(parser['importlinter']) != {'root_package': 'evolis'}:
        raise ValueError('expected the standalone Evolis import-linter config')
    if set(parser.sections()) != {'importlinter', 'importlinter:contract:five-layers'}:
        raise ValueError('expected exactly the five-layers import-linter contract')
    section = 'importlinter:contract:five-layers'
    options = dict(parser[section])
    raw_ignores = options.pop('ignore_imports', '')
    edges = set()
    for raw in raw_ignores.splitlines():
        if not raw.strip():
            continue
        edge = raw.strip()
        source, _, target = edge.partition(' -> ')
        if not (literal_module(source) and literal_module(target)):
            raise ValueError(f'expected a literal import-linter edge: {edge}')
        if edge in edges:
            raise ValueError(f'duplicate import-linter exception: {edge}')
        edges.add(edge)
    expected = [' : '.join(row) for row in reversed(LAYERS)]
    if (options.get('type') != 'layers' or options.get('containers') != 'evolis'
            or options.get('layers', '').strip().splitlines() != expected
            or options.get('unmatched_ignore_imports_alerting') != 'error'
            or options.keys() != {'name', 'type', 'containers', 'layers', 'unmatched_ignore_imports_alerting'}):
        raise ValueError('import-linter must enforce the five layers and reject stale exceptions')
    return options, edges


def check_linter_edges(found: Findings, exceptions: set[str]) -> list[str]:
    missing = sorted(found.linter_edges - exceptions)
    stale = sorted(exceptions - found.linter_edges)
    return [
        *(f'{LINTER}: unlisted reverse edge {edge}' for edge in missing),
        *(f'{LINTER}: remove stale or non-reverse exception {edge}' for edge in stale),
    ]


def trusted_io_entries(root: Path, commit: str) -> set[str]:
    """Bootstrap only from immutable source, not from the candidate's scan."""
    return set(cross_process_io.baseline(cross_process_io.archived_sites(root, commit)))


def reverse_ledger(actual: set[str], prior: set[str], reference: str) -> list[str]:
    """Count distinct resolved edges, not individual imported symbols or raw ignores."""
    def sources(edges: set[str]) -> Counter[str]:
        return Counter(edge.partition(' -> ')[0] for edge in edges)

    added, removed = actual - prior, prior - actual
    counts, gains, losses = sources(actual), sources(added), sources(removed)
    rows = [f'Reverse imports vs {reference}: {len(actual)} (net {len(actual) - len(prior):+d}, '
            f'added {len(added)}, removed {len(removed)})']
    for source in sorted(counts.keys() | losses.keys()):
        rows.append(f'  {source}: {counts[source]} (net {gains[source] - losses[source]:+d}, '
                    f'added {gains[source]}, removed {losses[source]})')
    rows.extend(f'  + {edge}' for edge in sorted(added))
    rows.extend(f'  - {edge}' for edge in sorted(removed))
    return rows


def check_base(
    root: Path, ref: str, baseline: dict, config: tuple[dict[str, str], set[str]],
    *, actual: set[str] | None = None,
) -> tuple[list[str], list[str]]:
    commit = git(root, 'rev-parse', '--verify', '--end-of-options', f'{ref}^{{commit}}').strip()
    errors, notes = [], []
    old = git_file(root, commit, BASELINE)
    if old is None:
        notes.append(f'{BASELINE} absent at {ref}; bootstrap (no prior AST baseline)')
    else:
        previous = load_baseline(old, legacy=True)
        if actual is not None and previous['reverse_imports'] != baseline['reverse_imports']:
            notes.extend(reverse_ledger(actual, set(previous['reverse_imports']), ref))
        # The only pre-rule allowance is the tracked legacy Hermes plugin tree.
        # Once the schema is present, removing the allowance makes it non-renewable.
        plugin = (SOURCE / '_plugin').as_posix()
        if 'underscore_paths' not in json.loads(old) and git_file(root, commit, f'{plugin}/__init__.py') is not None:
            previous['underscore_paths'] = [plugin]
        for key in ('reverse_imports', 'private_imports', 'missing_all', 'underscore_paths'):
            errors.extend(f'{key}: new baseline entry vs {ref}: {entry}'
                          for entry in sorted(set(baseline[key]) - set(previous[key])))
        for path, ceiling in sorted(baseline['oversized_files'].items()):
            if ceiling > previous['oversized_files'].get(path, MAX_LINES):
                errors.append(f'{path}: baseline ceiling grew vs {ref} to {ceiling}')
    if baseline['cross_process_io']:
        allowed_io = (set(previous['cross_process_io']) if old is not None and 'cross_process_io' in json.loads(old)
                      else trusted_io_entries(root, commit))
        errors.extend(f'cross_process_io: new baseline entry vs {ref}: {entry}'
                      for entry in sorted(set(baseline['cross_process_io']) - allowed_io))
    old = git_file(root, commit, LINTER)
    if old is None:
        notes.append(f'{LINTER} absent at {ref}; bootstrap (no prior import-linter exceptions)')
    else:
        # Only the trusted pre-train L3 spelling may be upgraded. The current
        # contract must independently include train, with no new exceptions.
        old_opts, old_edges = linter_settings(old.replace('\n    workflows\n', '\n    workflows : train\n'))
        opts, edges = config
        if opts != old_opts:
            errors.append(f'{LINTER}: import-linter contract settings changed vs {ref}')
        errors.extend(f'{LINTER}: new exception vs {ref}: {edge}' for edge in sorted(edges - old_edges))
    return errors, notes


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-ref', default=os.environ.get('EVOLIS_QUALITY_BASE_REF'),  # noqa: TID251
                        help='trusted git ref for monotonic baselines (env: EVOLIS_QUALITY_BASE_REF)')
    args = parser.parse_args()
    try:
        found = scan(ROOT)
        baseline = load_baseline((ROOT / BASELINE).read_text(encoding='utf-8'))
        actual = set(found.reverse)
        for row in reverse_ledger(actual, set(baseline['reverse_imports']), BASELINE):
            sys.stdout.write(f'{row}\n')
        config = linter_settings((ROOT / LINTER).read_text(encoding='utf-8'))
        errors = check_current(found, baseline) + check_linter_edges(found, config[1])
        if args.base_ref is not None:
            regressions, notes = check_base(ROOT, args.base_ref, baseline, config, actual=actual)
            errors.extend(regressions)
            for message in notes:
                sys.stdout.write(f'architecture: {message}\n')
    except (OSError, SyntaxError, ValueError, ImportError, configparser.Error, KeyError,
            subprocess.CalledProcessError, zipfile.BadZipFile) as exc:
        sys.stderr.write(f'architecture: {exc}\n')
        return 1
    for error in errors:
        sys.stderr.write(f'{error}\n')
    private_files = {key.split(' -> ', 1)[0] for key in found.private}
    sys.stdout.write(f'Architecture {"FAIL" if errors else "OK"}: {len(found.reverse)} reverse edges '
                     f'({found.reverse_sites} import bindings), {len(found.private_counts)} private import identities '
                     f'({found.private_sites} bindings across {len(private_files)} files), '
                     f'{len(found.missing_all)} missing __all__, {len(found.oversized)} oversized files, '
                     f'{len(found.underscore_paths)} underscore-prefixed paths.\n')
    return int(bool(errors))


if __name__ == '__main__':
    raise SystemExit(main())
