"""Partition unittest discovery at the tests root; packages keep their load_tests hooks."""

import json
import os
import sys
import unittest
from pathlib import Path

__all__ = ['shards']


def shards(root: Path) -> list[list[str]]:
    # Use the same default test*.py pattern as discovery, not just test_*.py.
    paths = list(root.iterdir()) if root.is_dir() else []
    entries = sorted(p.name for p in paths if p.is_file() and p.match('test*.py'))
    entries.extend(sorted(p.name for p in paths if p.is_dir() and (p / '__init__.py').is_file()))
    count = max(1, min(len(entries), 4, os.cpu_count() or 1))
    return [entries[i::count] for i in range(count)]


class _ShardLoader(unittest.TestLoader):
    def __init__(self, entries: list[str]):
        super().__init__()
        self.entries = set(entries)
        self.root = Path('tests').absolute()

    def _find_test_path(self, full_path, pattern, *args, **kwargs):
        # Filter before imports, including package initializers. The optional namespace
        # argument differs across Python versions; delegate all discovery semantics.
        path = Path(full_path)
        if path.parent == self.root and path.name not in self.entries:
            return None, False
        find = getattr(super(), '_find_test_path', None)
        if find is None:
            raise RuntimeError('Unsupported unittest discovery protocol')
        return find(full_path, pattern, *args, **kwargs)


class _Progress(unittest.TextTestResult):
    cases: Path

    def startTest(self, test):
        super().startTest(test)
        # Preserve progress independently of arbitrary stderr and long tracebacks.
        self.record(f'{test} ...')

    @classmethod
    def record(cls, line: str) -> None:
        with cls.cases.open('a', encoding='utf-8') as stream:
            stream.write(line[:512] + '\n')


class _Runner(unittest.TextTestRunner):
    def _makeResult(self):
        return _Progress(self.stream, self.descriptions, self.verbosity)


def _main() -> bool:
    index = int(sys.argv[1])
    # Pin the worker journal before discovery: imports and tests may change cwd or argv.
    root = Path.cwd().parent
    _Progress.cases = root / f'shard-{index}.cases'
    done = root / f'shard-{index}.done'
    groups = json.loads((root / 'shards.json').read_text(encoding='utf-8'))
    loader = _ShardLoader(groups[index])
    suite = loader.discover('tests')
    runner = _Runner(verbosity=2 if '-v' in sys.argv else 1)
    result = runner.run(suite)
    for case, _ in result.failures + result.errors:
        _Progress.record(f"ERROR: {getattr(case, 'test_case', case)}")
    for case in result.unexpectedSuccesses:
        _Progress.record(f'FAIL: {case}')
    if not result.wasSuccessful() or loader.errors or not any(groups):
        return False
    done.touch()
    return True


if __name__ == '__main__':
    sys.exit(0 if _main() else 1)
