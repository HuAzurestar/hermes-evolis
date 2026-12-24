#!/usr/bin/env python3
"""Run unittest discovery entries in parallel subprocesses with dynamic scheduling."""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

__all__ = ['RunConfig', 'discover_entries', 'order_entries', 'run_parallel', 'main']

_HEAVY_PREFIXES = (
    'test_train_',
    'test_merge_train_',
    'test_daemon_',
    'test_up_command',
    'test_query',
    'test_dashboard_',
    'test_github_delivery',
    'test_release_promotion',
    'test_math_role_dispatch',
    'integration',
)
_DEFAULT_MAX_AUTO_WORKERS = 8


@dataclass(frozen=True)
class RunConfig:
    start_dir: Path
    pattern: str = 'test*.py'
    workers: int = 0
    verbose: bool = False
    failfast: bool = False
    timeout: float | None = 600.0
    top_slowest: int = 10


@dataclass(frozen=True)
class EntryOutcome:
    entry: str
    ok: bool
    elapsed: float
    tests_run: int
    skipped: int
    failures: int
    errors: int
    unexpected_successes: int
    loader_errors: int
    timed_out: bool
    returncode: int | None
    output: str


def discover_entries(start_dir: Path, pattern: str = 'test*.py') -> list[str]:
    """Return top-level test files and packages matching unittest discovery."""
    if not start_dir.is_dir():
        return []
    paths = list(start_dir.iterdir())
    files = sorted(p.name for p in paths if p.is_file() and fnmatch.fnmatch(p.name, pattern))
    packages = sorted(p.name for p in paths if p.is_dir() and (p / '__init__.py').is_file())
    return [*files, *packages]


def order_entries(entries: list[str]) -> list[str]:
    """Schedule known heavy test modules first to minimize parallel tail latency."""
    def sort_key(name: str) -> tuple[int, str]:
        for rank, prefix in enumerate(_HEAVY_PREFIXES):
            if name == prefix or name.startswith(prefix):
                return (rank, name)
        return (len(_HEAVY_PREFIXES), name)

    return sorted(entries, key=sort_key)


def default_workers(entry_count: int) -> int:
    cpus = os.cpu_count() or 1
    return max(1, min(entry_count, cpus, _DEFAULT_MAX_AUTO_WORKERS))


class _EntryLoader(unittest.TestLoader):
    def __init__(self, entry: str, root: Path):
        super().__init__()
        self.entry = entry
        self.root = root.resolve()

    def _find_test_path(self, full_path: str, pattern: str, *args: object, **kwargs: object):
        path = Path(full_path)
        if path.parent.resolve() == self.root and path.name != self.entry:
            return None, False
        find = getattr(super(), '_find_test_path', None)
        if find is None:
            raise RuntimeError('Unsupported unittest discovery protocol')
        return find(full_path, pattern, *args, **kwargs)


def _prepare_worker_sys_path() -> None:
    """Match `python -m unittest discover` sys.path so imports target the installed package."""
    script_dir = str(Path(__file__).resolve().parent)
    cwd = str(Path.cwd())
    sys.path[:] = [p for p in sys.path if p != script_dir]
    if not sys.path or sys.path[0] != cwd:
        sys.path.insert(0, cwd)


def _run_worker(start_dir: str, pattern: str, entry: str, result_file: str, *, verbose: bool) -> int:
    # Pin paths before discovery because tests may call os.chdir().
    result_path = Path(result_file).resolve()
    root = Path(start_dir).resolve()
    _prepare_worker_sys_path()
    started = time.monotonic()
    loader = _EntryLoader(entry, root)
    suite = loader.discover(str(root), pattern=pattern)
    runner = unittest.TextTestRunner(verbosity=2 if verbose else 1)
    result = runner.run(suite)
    ok = result.wasSuccessful() and not loader.errors
    payload = {
        'entry': entry,
        'ok': ok,
        'elapsed': round(time.monotonic() - started, 3),
        'tests_run': result.testsRun,
        'skipped': len(result.skipped),
        'failures': len(result.failures),
        'errors': len(result.errors),
        'unexpected_successes': len(result.unexpectedSuccesses),
        'loader_errors': len(loader.errors),
    }
    result_path.write_text(json.dumps(payload), encoding='utf-8')
    return 0 if ok else 1


def _run_entry_subprocess(
    script_path: Path,
    config: RunConfig,
    entry: str,
    result_file: Path,
) -> EntryOutcome:
    # Normalize any relative '..' segments while preserving venv python symlinks.
    python_exe = os.path.normpath(os.path.abspath(sys.executable))
    cmd = [
        python_exe,
        '-B',
        str(script_path),
        '--worker-entry',
        entry,
        '--result-file',
        str(result_file),
        '-s',
        str(config.start_dir),
        '-p',
        config.pattern,
    ]
    if config.verbose:
        cmd.append('-v')
    started = time.monotonic()
    try:
        proc = subprocess.run(  # noqa: S603 - fixed Python interpreter and runner script
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=config.timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        elapsed = time.monotonic() - started
        out = exc.stdout if isinstance(exc.stdout, str) else ''
        return EntryOutcome(
            entry=entry,
            ok=False,
            elapsed=elapsed,
            tests_run=0,
            skipped=0,
            failures=0,
            errors=1,
            unexpected_successes=0,
            loader_errors=0,
            timed_out=True,
            returncode=None,
            output=out,
        )
    elapsed = time.monotonic() - started
    if not result_file.is_file():
        return EntryOutcome(
            entry=entry,
            ok=False,
            elapsed=elapsed,
            tests_run=0,
            skipped=0,
            failures=0,
            errors=1,
            unexpected_successes=0,
            loader_errors=0,
            timed_out=False,
            returncode=proc.returncode,
            output=proc.stdout + f'\nWorker exited ({proc.returncode}) without completing result file.\n',
        )
    data = json.loads(result_file.read_text(encoding='utf-8'))
    ok = proc.returncode == 0 and bool(data.get('ok'))
    return EntryOutcome(
        entry=entry,
        ok=ok,
        elapsed=elapsed,
        tests_run=int(data.get('tests_run', 0)),
        skipped=int(data.get('skipped', 0)),
        failures=int(data.get('failures', 0)),
        errors=int(data.get('errors', 0)),
        unexpected_successes=int(data.get('unexpected_successes', 0)),
        loader_errors=int(data.get('loader_errors', 0)),
        timed_out=False,
        returncode=proc.returncode,
        output=proc.stdout,
    )


def _format_status(outcome: EntryOutcome) -> str:
    if outcome.timed_out:
        return 'TIMEOUT'
    return 'OK' if outcome.ok else 'FAIL'


def run_parallel(config: RunConfig) -> tuple[bool, list[EntryOutcome]]:
    entries = order_entries(discover_entries(config.start_dir, pattern=config.pattern))
    if not entries:
        sys.stderr.write(f'No test entries found in {config.start_dir} matching {config.pattern!r}.\n')
        return False, []
    worker_count = default_workers(len(entries)) if config.workers <= 0 else min(config.workers, len(entries))
    script_path = Path(__file__).resolve()
    started = time.monotonic()
    total = len(entries)
    outcomes: list[EntryOutcome] = []
    stop_event = threading.Event()
    sys.stdout.write(
        f'Running {total} test entries from {config.start_dir} with {worker_count} workers...\n'
    )
    sys.stdout.flush()

    with tempfile.TemporaryDirectory(prefix='evolis-parallel-tests-') as tmp_dir:
        result_dir = Path(tmp_dir)
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            pending = {}
            entry_iter = iter(enumerate(entries))

            def submit_next() -> bool:
                if stop_event.is_set():
                    return False
                try:
                    idx, entry = next(entry_iter)
                except StopIteration:
                    return False
                fut = pool.submit(
                    _run_entry_subprocess,
                    script_path,
                    config,
                    entry,
                    result_dir / f'entry-{idx}.json',
                )
                pending[fut] = entry
                return True

            for _ in range(worker_count):
                if not submit_next():
                    break

            completed = 0
            while pending:
                done_future = next(as_completed(list(pending)))
                pending.pop(done_future)
                outcome = done_future.result()
                outcomes.append(outcome)
                completed += 1
                status = _format_status(outcome)
                sys.stdout.write(
                    f'[{completed:3d}/{total}] {status:<7s} {outcome.elapsed:6.2f}s '
                    f'({outcome.tests_run:3d} tests) {outcome.entry}\n'
                )
                if not outcome.ok:
                    sys.stdout.write(f'--- output: {outcome.entry} ---\n{outcome.output}\n')
                    if config.failfast:
                        stop_event.set()
                sys.stdout.flush()
                submit_next()

    wall = time.monotonic() - started
    _print_summary(outcomes, total_entries=total, worker_count=worker_count, wall=wall, top_slowest=config.top_slowest)
    all_ok = len(outcomes) == total and all(o.ok for o in outcomes)
    return all_ok, outcomes


def _print_summary(
    outcomes: list[EntryOutcome],
    *,
    total_entries: int,
    worker_count: int,
    wall: float,
    top_slowest: int,
) -> None:
    tests_run = sum(o.tests_run for o in outcomes)
    skipped = sum(o.skipped for o in outcomes)
    failed_entries = [o for o in outcomes if not o.ok]
    if top_slowest > 0 and outcomes:
        sys.stdout.write(f'\nTop {min(top_slowest, len(outcomes))} slowest test entries:\n')
        for item in sorted(outcomes, key=lambda o: o.elapsed, reverse=True)[:top_slowest]:
            sys.stdout.write(f'  {item.elapsed:6.2f}s  ({item.tests_run:3d} tests)  {item.entry}\n')
    status = 'OK' if not failed_entries and len(outcomes) == total_entries else 'FAILED'
    detail = f' (skipped={skipped})' if skipped else ''
    sys.stdout.write(
        f'\nRan {tests_run} tests across {len(outcomes)}/{total_entries} entries '
        f'in {wall:.2f}s ({worker_count} workers) — {status}{detail}\n'
    )
    if failed_entries:
        names = ', '.join(o.entry for o in failed_entries)
        sys.stdout.write(f'Failed entries ({len(failed_entries)}): {names}\n')
    sys.stdout.flush()


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('-s', '--start-directory', default='tests', help='Directory to start discovery')
    parser.add_argument('-p', '--pattern', default='test*.py', help='Pattern to match test files')
    parser.add_argument('-j', '--workers', type=int, default=0, help='Number of parallel workers (0 = auto)')
    parser.add_argument('-v', '--verbose', action='store_true', help='Run workers with unittest verbosity=2')
    parser.add_argument('--failfast', action='store_true', help='Stop scheduling new entries on first failure')
    parser.add_argument('--timeout', type=float, default=600.0, help='Per-entry timeout in seconds (0 = none)')
    parser.add_argument('--top-slowest', type=int, default=10, help='Show top N slowest entries in summary')
    parser.add_argument('--worker-entry', default=None, help=argparse.SUPPRESS)
    parser.add_argument('--result-file', default=None, help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.worker_entry is not None:
        if not args.result_file:
            sys.stderr.write('--result-file is required with --worker-entry\n')
            return 2
        return _run_worker(
            args.start_directory,
            args.pattern,
            args.worker_entry,
            args.result_file,
            verbose=args.verbose,
        )
    config = RunConfig(
        start_dir=Path(args.start_directory),
        pattern=args.pattern,
        workers=args.workers,
        verbose=args.verbose,
        failfast=args.failfast,
        timeout=None if args.timeout <= 0 else args.timeout,
        top_slowest=args.top_slowest,
    )
    ok, _ = run_parallel(config)
    return 0 if ok else 1


if __name__ == '__main__':
    raise SystemExit(main())
