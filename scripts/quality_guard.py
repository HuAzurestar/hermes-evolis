"""Check runtime-source diagnostics against a shrink-only, line-number-free baseline."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
SOURCE = PurePosixPath('src/evolis')
CONFIG = SOURCE / 'core/config'
STORAGE = SOURCE / 'storage'
BASELINES = {tool: f'quality/{tool}.jsonl' for tool in ('ruff', 'pyright')}
ENV_APIS = frozenset(f'`os.{name}`' for name in (
    'environ', 'environb', 'getenv', 'getenvb', 'putenv', 'unsetenv',
))
Key = tuple[str, str, str, str]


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
    return rule == 'invalid-syntax' or (rule == 'S608' and PurePosixPath(path).is_relative_to(STORAGE))


def load_baseline(text: str, label: str) -> Counter[Key]:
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
            if key in baseline or non_baselinable(path, rule):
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
    return {tool: load_baseline(git('show', f'{commit}:{path}'), f'{ref}:{path}')
            for tool, path in BASELINES.items()}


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
            if tool == 'ruff' and (rule.startswith(('S', 'T20')) or rule == 'TID251'):
                if file not in sources:
                    sources[file] = file.read_text(encoding='utf-8').splitlines()
                end = row['end_location']['row']
                anchor = '\n'.join(part.strip() for part in sources[file][line - 1:end])
            diagnostics.append(Diagnostic((path, rule, message, anchor), line, column))
        return diagnostics
    except (ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
        raise GuardError(f'invalid {tool} diagnostic output: {exc}\n{result.stderr.strip()}') from exc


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
