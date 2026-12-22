"""Promotion test process boundary. The supervisor runs once inside uv's environment."""

import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

__all__ = ['COMMAND', 'TIMEOUT', 'run_suite', 'shard_diagnostics']

TIMEOUT = 1500
COMMAND = ('uv', 'run', '--isolated', '--no-project', '--with', '.', 'python', '-I', '-B', '../supervisor.py')


def run_suite(checkout: Path, worker: Path, groups: list[list[str]],
              command: tuple[str, ...], env: dict[str, str]) -> None:
    """Stage the trusted runner outside the candidate, including for older candidates."""
    root = checkout.parent
    shutil.copyfile(__file__, root / 'supervisor.py')
    shutil.copyfile(worker, root / 'suite.py')
    (root / 'shards.json').write_text(json.dumps(groups), encoding='utf-8')
    _launch(subprocess.run, checkout, command, env)


def _launch(run: Callable, checkout: Path, command: tuple[str, ...], env: dict[str, str]) -> None:
    if command not in (COMMAND, (*COMMAND, '-v')):
        raise ValueError('Unexpected promotion command')
    # One absolute budget includes environment resolution, build and all workers.
    deadline = time.monotonic() + TIMEOUT
    run(command, cwd=checkout, check=True, capture_output=True, timeout=TIMEOUT, env=env,
        input=str(deadline).encode('ascii'))


def shard_diagnostics(root: Path) -> list[tuple[str, str, bytes]]:
    """Keep only a bounded tail per incomplete/failed shard, in scheduling order."""
    rows = []
    for path in sorted(root.glob('shard-*.log')):
        status = path.with_suffix('.status')
        state = 'running'
        if status.exists():
            state = 'passed' if status.read_bytes() == b'passed' else 'failed'
        if state == 'passed':
            continue
        tail = _tail(path)
        cases = path.with_suffix('.cases')
        if cases.is_file():
            tail += b'\n' + _tail(cases)
        rows.append((path.stem, state, tail))
    return rows


def _tail(path: Path) -> bytes:
    with path.open('rb') as stream:
        stream.seek(max(0, os.fstat(stream.fileno()).st_size - 65536))
        return stream.read(65536)


def _worker(run: Callable, index: int, deadline: float) -> bool:
    log = Path(f'../shard-{index}.log')
    # As with python -m unittest, make the checkout (including scripts/) importable.
    # -c, unlike stdin, leaves no fictitious <stdin> path for multiprocessing spawn.
    # Only the staged, trusted runner is code. Module names stay in the JSON manifest.
    runner = Path('../suite.py').read_text(encoding='utf-8')
    command = [sys.executable, '-E', '-s', '-B', '-c', runner, str(index), *sys.argv[1:]]
    with log.open('wb') as stream:
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(command, 0)
            result = run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=stream, timeout=remaining, check=False)
        except subprocess.TimeoutExpired:
            return False  # no status: this shard was active at the deadline
    passed = result.returncode == 0 and log.with_suffix('.done').is_file()
    log.with_suffix('.status').write_text('passed' if passed else 'failed', encoding='ascii')
    return passed


def _supervise() -> bool:
    # Leave time to reap workers and return diagnostics before the outer hard limit.
    deadline = float(sys.stdin.buffer.read()) - 2
    groups = json.loads(Path('../shards.json').read_text(encoding='utf-8'))
    with ThreadPoolExecutor(max_workers=len(groups)) as pool:
        jobs = [pool.submit(_worker, subprocess.run, i, deadline) for i in range(len(groups))]
        results = [job.result() for job in jobs]
        return all(results)


if __name__ == '__main__':
    sys.exit(0 if _supervise() else 1)
