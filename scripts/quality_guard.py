"""Check runtime-source diagnostics against a shrink-only, line-number-free baseline."""

from __future__ import annotations

import argparse
import ast
import io
import json
import os
import subprocess
import sys
import tempfile
import tokenize
import zipfile
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
SOURCE = PurePosixPath('src/evolis')
CONFIG = SOURCE / 'core/config'
STORAGE = SOURCE / 'storage'
TRAIN_STORE = SOURCE / 'train/store.py'
ANNOTATION_SCOPES = tuple(SOURCE / layer for layer in ('ports', 'contracts', 'core'))
TYPING_MODULES = {'typing', 'typing_extensions'}
BASELINES = {tool: f'quality/{tool}.jsonl' for tool in ('ruff', 'pyright')}
ENV_APIS = frozenset(f'`os.{name}`' for name in (
    'environ', 'environb', 'getenv', 'getenvb', 'putenv', 'unsetenv',
))
Key = tuple[str, str, str, str]
HIGH_RISK = ('reportAttributeAccessIssue', 'reportArgumentType', 'reportOptionalSubscript')
WATCH = ('C901', 'PLR2004', 'S603')
MECHANICAL_TYPES = frozenset({
    'reportUnknownArgumentType', 'reportUnknownVariableType', 'reportUnknownMemberType',
    'reportUnknownParameterType', 'reportMissingParameterType',
})


class GuardError(Exception):
    pass


@dataclass(frozen=True)
class Diagnostic:
    key: Key
    line: int
    column: int


def source_path(path: str) -> bool:
    parsed = PurePosixPath(path)
    return (parsed.is_relative_to(SOURCE) and parsed.suffix == '.py'
            and '..' not in parsed.parts and parsed.as_posix() == path)


def non_baselinable(path: str, rule: str) -> bool:
    source = PurePosixPath(path)
    return rule == 'invalid-syntax' or (rule == 'S608' and (source.is_relative_to(STORAGE) or source == TRAIN_STORE))


def load_baseline(text: str, label: str, *, historical: bool = False) -> Counter[Key]:
    baseline: Counter[Key] = Counter()
    for line, entry in enumerate(text.removesuffix('\n').split('\n') if text else (), 1):
        try:
            row = json.loads(entry)
            if not isinstance(row, list) or len(row) != 5:
                raise ValueError('expected [path, rule, message, anchor, count]')
            path, rule, message, anchor, count = row
            if (not all(isinstance(item, str) for item in row[:4]) or not source_path(path)
                    or not rule or not message or type(count) is not int or count < 1):
                raise ValueError('invalid baseline entry')
            key = (path, rule, message, anchor)
            # A retirement must still allow reading the previous commit, never the working file.
            retired = historical and rule.partition(':')[2] in HIGH_RISK
            if key in baseline or (not retired and non_baselinable(path, rule)):
                raise ValueError('duplicate or non-baselinable diagnostic')
            baseline[key] = count
        except ValueError as exc:
            raise GuardError(f'{label}:{line}: {exc}') from exc
    return baseline


def render_baseline(counts: Counter[Key]) -> str:
    return ''.join(json.dumps([*key, count], ensure_ascii=False) + '\n'
                   for key, count in sorted(counts.items()))


def trusted_baselines(root: Path, ref: str) -> dict[str, Counter[Key]] | None:
    def git(*args: str) -> str:
        return subprocess.run(['git', *args], cwd=root, check=True, capture_output=True,
                              text=True, encoding='utf-8').stdout

    commit = git('rev-parse', '--verify', '--end-of-options', f'{ref}^{{commit}}').strip()
    files = set(git('ls-tree', '-r', '--name-only', commit, '--', *BASELINES.values()).splitlines())
    if not files:
        return None  # Initial bootstrap only: neither baseline existed at the trusted ref.
    if files != set(BASELINES.values()):
        raise GuardError(f'{ref}: incomplete trusted quality baselines')
    baselines = {tool: load_baseline(git('show', f'{commit}:{path}'), f'{ref}:{path}', historical=True)
                 for tool, path in BASELINES.items()}
    guard_path = 'scripts/quality_guard.py'
    if git('ls-tree', commit, '--', guard_path):
        prior = git('show', f'{commit}:{guard_path}')
        if 'def initial_annotation_debt(' not in prior:
            baselines['ruff'].update(initial_annotation_debt(root, commit))
        if 'def anchor_legacy_numbers(' not in prior:
            anchor_legacy_numbers(root, commit, baselines['ruff'])
    return baselines


def source_archive(root: Path, commit: str, paths: list[str]) -> bytes:
    return subprocess.run(['git', 'archive', '--format=zip', commit, '--', *paths], cwd=root,
                          check=True, capture_output=True).stdout


def anchor_legacy_numbers(root: Path, commit: str, baseline: Counter[Key]) -> None:
    """Upgrade only existing PLR2004 identities using trusted, never candidate, source."""
    legacy = Counter({key: n for key, n in baseline.items() if key[1] == 'PLR2004'})
    if not legacy:
        return
    paths = sorted({key[0] for key in legacy})
    archive = source_archive(root, commit, paths)
    with tempfile.TemporaryDirectory() as directory, zipfile.ZipFile(io.BytesIO(archive)) as snapshot:
        trusted = Path(directory).resolve()
        for path in paths:
            target = trusted / path
            target.parent.mkdir(parents=True, exist_ok=True)
            if path not in snapshot.namelist():
                raise GuardError(f'missing trusted PLR2004 source: {path}')
            target.write_bytes(snapshot.read(path))
        findings = collect(trusted, 'ruff', [
            'check', '--isolated', '--target-version', 'py310', '--select', 'PLR2004',
            '--ignore-noqa', '--output-format', 'json', *paths,
        ])
    if Counter((*d.key[:3], '') for d in findings) != legacy:
        raise GuardError('trusted PLR2004 diagnostics do not match the legacy baseline')
    baseline -= legacy
    baseline.update(d.key for d in findings)


def commands() -> dict[str, list[str]]:
    return {
        'ruff': ['check', '--config', 'pyproject.toml', '--ignore-noqa', '--output-format', 'json', str(SOURCE)],
        'pyright': ['--project', 'pyproject.toml', '--pythonpath', sys.executable, '--outputjson'],
    }


def payload_relative_import(root: Path, path: str, text: str, payload: set[str]) -> bool:
    # The installer relocates these modules under the Hermes plugin namespace.
    # A waiver for an unrelated rule or a host-only module has no effect.
    if not text.endswith('# noqa: TID252 - relocatable Hermes payload'):
        return False
    plugin = root / SOURCE / '_plugin'
    if not payload:
        from evolis.adapters.hermes.lifecycle_payload import discover_payload
        payload.update(discover_payload(plugin))
    relative = PurePosixPath(path).relative_to(SOURCE)
    installed = relative.relative_to('_plugin') if relative.is_relative_to('_plugin') else relative
    return installed.as_posix() in payload


def collect(root: Path, tool: str, args: list[str]) -> list[Diagnostic]:
    result = subprocess.run([sys.executable, '-m', tool, *args], cwd=root, capture_output=True,
                            text=True, encoding='utf-8')
    if result.returncode not in (0, 1):
        raise GuardError(f'{tool} exited {result.returncode}: {(result.stderr or result.stdout).strip()}')
    try:
        payload = json.loads(result.stdout)
        if tool == 'ruff':
            rows = payload
            expected_exit = int(bool(rows))
        else:
            rows = payload['generalDiagnostics']
            summary = payload['summary']
            if type(summary['filesAnalyzed']) is not int or summary['filesAnalyzed'] < 1:
                raise ValueError('no Pyright files analyzed')
            severities = Counter(row['severity'] for row in rows)
            for severity in ('error', 'warning', 'information'):
                if summary[f'{severity}Count'] != severities.pop(severity, 0):
                    raise ValueError(f'inconsistent Pyright {severity} total')
            if severities:
                raise ValueError(f'unknown Pyright diagnostic severities: {severities}')
            expected_exit = int(bool(summary['errorCount']))
        if not isinstance(rows, list) or result.returncode != expected_exit:
            raise ValueError('exit status and diagnostics disagree')
        diagnostics = []
        sources: dict[Path, list[str]] = {}
        payload_files: set[str] = set()
        for row in rows:
            if tool == 'ruff':
                filename = row['filename']
                rule = row['code']
                line, column = row['location']['row'], row['location']['column']
            else:
                filename = row['file']
                rule = f"{row['severity']}:{row.get('rule') or 'unclassified'}"
                line = row['range']['start']['line'] + 1
                column = row['range']['start']['character'] + 1
            file = Path(filename).resolve()
            path = file.relative_to(root).as_posix()
            if not source_path(path) or not isinstance(rule, str) or not rule:
                raise ValueError(f'unexpected diagnostic: {path}, {rule}')
            message = ' '.join(row['message'].replace(str(root) + os.sep, '').split())
            env_access = rule == 'TID251' and message.split(' ', 1)[0] in ENV_APIS
            if env_access and PurePosixPath(path).is_relative_to(CONFIG):
                continue
            if rule == 'TID252':
                if file not in sources:
                    sources[file] = file.read_text(encoding='utf-8').splitlines()
                if payload_relative_import(root, path, sources[file][line - 1], payload_files):
                    continue
            anchor = ''
            # Freeze the specific source for safety findings, not a per-file allowance.
            if tool == 'ruff' and (rule.startswith(('S', 'T20')) or rule in {'TID251', 'ANN401', 'PLR2004'}):
                if file not in sources:
                    sources[file] = file.read_text(encoding='utf-8').splitlines()
                end = row['end_location']['row']
                anchor = '\n'.join(part.strip() for part in sources[file][line - 1:end])
            diagnostics.append(Diagnostic((path, rule, message, anchor), line, column))
        return diagnostics
    except (ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
        raise GuardError(f'invalid {tool} diagnostic output: {exc}\n{result.stderr.strip()}') from exc


def typing_names(tree: ast.Module) -> dict[str, str]:
    names = {module: module for module in TYPING_MODULES}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in TYPING_MODULES:
                    names[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module in TYPING_MODULES and node.level == 0:
            for alias in node.names:
                names[alias.asname or alias.name] = f'{node.module}.{alias.name}'
    return names


def typing_member(node: ast.AST, names: dict[str, str]) -> str | None:
    if isinstance(node, ast.Name):
        qualified = names.get(node.id, '')
        return qualified.partition('.')[2] or None
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        if names.get(node.value.id) in TYPING_MODULES:
            return node.attr
    return None


def has_explicit_any(node: ast.AST, names: dict[str, str]) -> bool:
    if typing_member(node, names) == 'Any':
        return True
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        try:
            return has_explicit_any(ast.parse(node.value, mode='eval').body, names)
        except SyntaxError:
            return False
    if isinstance(node, ast.Subscript):
        kind = typing_member(node.value, names)
        if kind == 'Literal':
            return False
        if kind == 'Annotated' and isinstance(node.slice, ast.Tuple) and node.slice.elts:
            return has_explicit_any(node.slice.elts[0], names)
    return any(has_explicit_any(child, names) for child in ast.iter_child_nodes(node))


def explicit_annotations(tree: ast.Module, names: dict[str, str]) -> Iterator[tuple[str, ast.expr]]:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.returns is not None:
                yield node.name, node.returns
            args = node.args
            parameters = [*args.posonlyargs, *args.args, args.vararg, *args.kwonlyargs, args.kwarg]
            for arg in parameters:
                if arg is not None and arg.annotation is not None:
                    yield f'{node.name}.{arg.arg}', arg.annotation
        elif isinstance(node, ast.AnnAssign):
            binding = ast.unparse(node.target)
            yield binding, node.annotation
            if node.value is not None and typing_member(node.annotation, names) == 'TypeAlias':
                yield binding, node.value


def annotation_findings(root: Path, native: list[Diagnostic]) -> list[Diagnostic]:
    """Catch explicit Any annotations Ruff ANN401 doesn't inspect, including generic arguments."""
    covered = {(d.key[0], d.line, d.column) for d in native if d.key[1] == 'ANN401'}
    findings = []
    for scope in ANNOTATION_SCOPES:
        for file in sorted((root / scope).rglob('*.py')):
            with tokenize.open(file) as stream:
                source = stream.read()
            path = file.relative_to(root).as_posix()
            try:
                tree = ast.parse(source, path)
            except SyntaxError:
                continue  # Ruff reports invalid syntax independently.
            names = typing_names(tree)
            lines = source.splitlines()
            for binding, annotation in explicit_annotations(tree, names):
                if not has_explicit_any(annotation, names):
                    continue
                line = annotation.lineno
                column = len(lines[line - 1].encode()[:annotation.col_offset].decode()) + 1
                if (path, line, column) not in covered:
                    anchor = ' '.join(ast.get_source_segment(source, annotation).split())
                    message = f'Explicit typing.Any in `{binding}` not covered by Ruff ANN401'
                    findings.append(Diagnostic((path, 'ANN401', message, anchor), line, column))
    return findings


def initial_annotation_debt(root: Path, commit: str) -> Counter[Key]:
    """Replay just the new rule over immutable trusted source on schema introduction."""
    scopes = [scope.as_posix() for scope in ANNOTATION_SCOPES]
    tracked = subprocess.run(['git', 'ls-tree', '--name-only', commit, '--', *scopes], cwd=root,
                             check=True, capture_output=True, text=True, encoding='utf-8').stdout.splitlines()
    if not tracked:
        return Counter()
    archive = source_archive(root, commit, tracked)
    with tempfile.TemporaryDirectory() as directory, zipfile.ZipFile(io.BytesIO(archive)) as snapshot:
        trusted = Path(directory).resolve()
        for member in snapshot.infolist():
            if member.is_dir() or not source_path(member.filename):
                continue
            # Write the archive bytes as a regular file; do not follow archive symlinks.
            target = trusted / member.filename
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(snapshot.read(member))
        native = collect(trusted, 'ruff', [
            'check', '--isolated', '--target-version', 'py310', '--select', 'ANN401',
            '--ignore-noqa', '--output-format', 'json', *tracked,
        ])
        return Counter(d.key for d in [*native, *annotation_findings(trusted, native)])


def risk(rule: str) -> str:
    name = rule.rpartition(':')[2]
    if name in HIGH_RISK:
        return 'high'
    if name in WATCH:
        return 'medium'
    if name in MECHANICAL_TYPES or name.startswith(('I00', 'W', 'E50', 'UP', 'ANN', 'TID252')):
        return 'low'
    return 'other'  # Do not silently classify new rules or security findings as mechanical.


def report_debt(current: dict[str, Counter[Key]], reference: dict[str, Counter[Key]]) -> None:
    def totals(data: dict[str, Counter[Key]]) -> Counter[str]:
        result: Counter[str] = Counter()
        for counts in data.values():
            for (_, rule, _, _), count in counts.items():
                result[risk(rule)] += count
        return result

    now, before = totals(current), totals(reference)
    for tier in ('high', 'medium', 'low', 'other'):
        print(f'quality: {tier}={now[tier]} (net {now[tier] - before[tier]:+d})')
    watched: Counter[tuple[str, str]] = Counter()
    for counts in current.values():
        for (path, rule, _, _), count in counts.items():
            if risk(rule) in ('high', 'medium'):
                watched[path, rule] += count
    for (path, rule), count in sorted(watched.items()):
        print(f'  {risk(rule)} {path}: {rule} x{count}')


def check_retirements(before: Counter[Key], now: Counter[Key]) -> bool:
    """Require permanent non_baselinable registration in the last cleanup change."""
    remaining = {rule.partition(':')[2] for _, rule, _, _ in now}
    initial = {rule.partition(':')[2] for _, rule, _, _ in before}
    cleared = (initial & set(HIGH_RISK)) - remaining
    for name in sorted(cleared):
        paths = {path for path, rule, _, _ in before if rule.partition(':')[2] == name}
        if not all(non_baselinable(path, f'{severity}:{name}') for path in paths
                   for severity in ('error', 'warning', 'information')):
            print(f'quality: register cleared {name} in non_baselinable before pruning', file=sys.stderr)
            return False
    return True


def show_delta(tool: str, label: str, delta: Counter[Key]) -> None:
    if not delta:
        return
    print(f'{tool}: {delta.total()} {label}', file=sys.stderr)
    for (path, rule, message, anchor), count in sorted(delta.items())[:20]:
        print(f'  {path}: {rule} {message} (×{count})', file=sys.stderr)
        if anchor:
            print(f'    {anchor}', file=sys.stderr)
    if len(delta) > 20:
        print(f'  … {len(delta) - 20} more diagnostic identities', file=sys.stderr)


def check(root: Path, base_ref: str | None, *, prune: bool = False) -> int:
    baselines = {tool: load_baseline((root / path).read_text(encoding='utf-8'), path)
                 for tool, path in BASELINES.items()}
    trusted = trusted_baselines(root, base_ref) if base_ref else None
    if base_ref and trusted is None:
        print('quality: trusted ref predates both baselines (bootstrap)')
    clean = True
    stale = False
    current = {}
    for tool, args in commands().items():
        baseline = baselines[tool]
        if trusted is not None:
            grown = baseline - trusted[tool]
            show_delta(tool, 'baseline additions versus trusted ref', grown)
            clean = clean and not grown
        diagnostics = collect(root, tool, args)
        if tool == 'ruff':
            diagnostics += annotation_findings(root, diagnostics)
        current[tool] = counts = Counter(diagnostic.key for diagnostic in diagnostics)
        new = counts - baseline
        new_total = new.total()
        reported = 0
        for diagnostic in diagnostics:
            if reported < 20 and new[diagnostic.key] > 0:
                path, rule, message, _ = diagnostic.key
                print(f'{tool}: {path}:{diagnostic.line}:{diagnostic.column}: {rule} {message}', file=sys.stderr)
                new[diagnostic.key] -= 1
                reported += 1
        if new_total > reported:
            print(f'{tool}: … {new_total - reported} more new diagnostics', file=sys.stderr)
        if new_total:
            clean = False
        removed = baseline - counts
        show_delta(tool, 'stale baseline entries', removed)
        stale = stale or bool(removed)
        print(f'{tool}: {counts.total()} diagnostics ({baseline.total()} baselined)')
    reference = trusted if trusted is not None else baselines
    report_debt(current, reference)
    clean = check_retirements(reference['pyright'], current['pyright']) and clean
    if clean and stale and prune:
        for tool, path in BASELINES.items():
            (root / path).write_text(render_baseline(current[tool]), encoding='utf-8')
        print('quality: pruned stale baseline entries')
    elif clean and stale:
        print('quality: rerun with --prune to remove stale baseline entries', file=sys.stderr)
        return 1
    return 0 if clean else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prune', action='store_true', help='remove stale entries if there are no regressions')
    options = parser.parse_args()
    try:
        return check(ROOT, os.environ.get('EVOLIS_QUALITY_BASE_REF'), prune=options.prune)
    except (GuardError, OSError, UnicodeError, subprocess.CalledProcessError) as exc:
        print(f'quality: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
