"""Exercise scripts/run_tests_parallel.py with real worker subprocesses."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

__all__: list[str] = []

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts/run_tests_parallel.py'

sys.path.insert(0, str(ROOT / 'scripts'))
try:
    import run_tests_parallel as runner
finally:
    sys.path.pop(0)


class ParallelTestRunnerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.tests = self.root / 'tests'
        self.tests.mkdir()

    def write_test(self, rel_path: str, body: str) -> None:
        path = self.tests / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        indented = ''.join(f'        {line}\n' for line in body.splitlines())
        path.write_text(
            'import unittest\n\nclass Probe(unittest.TestCase):\n    def test_case(self):\n' + indented,
            encoding='utf-8',
        )

    def invoke(self, *extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603 - fixed Python runner script
            [sys.executable, str(SCRIPT), '-s', str(self.tests), *extra],
            cwd=self.root,
            capture_output=True,
            text=True,
            encoding='utf-8',
            check=False,
            timeout=30,
        )

    def test_order_entries_schedules_heavy_modules_first(self):
        ordered = runner.order_entries([
            'test_alpha.py',
            'test_train_disposition.py',
            'test_daemon_cli_mcp.py',
            'test_merge_train_flow.py',
            'integration',
            'test_zebra.py',
        ])
        expected = [
            'test_train_disposition.py',
            'test_merge_train_flow.py',
            'test_daemon_cli_mcp.py',
            'integration',
            'test_alpha.py',
            'test_zebra.py',
        ]
        if ordered != expected:
            self.fail(f'Unexpected order: {ordered}')

    def test_parallel_overlap_nonunderscore_names_and_nested_packages(self):
        for name, other in (('testA', 'test_b'), ('test_b', 'testA')):
            self.write_test(
                f'{name}.py',
                f"""import os, time
from pathlib import Path
Path({str(self.root / name)!r}).write_text(str(os.getpid()), encoding='utf-8')
for _ in range(200):
    if Path({str(self.root / other)!r}).exists():
        break
    time.sleep(0.02)
else:
    self.fail('workers did not overlap')""",
            )
        pkg = self.tests / 'nested'
        pkg.mkdir()
        (pkg / '__init__.py').write_text('', encoding='utf-8')
        self.write_test(
            'nested/test_inner.py',
            f"from pathlib import Path\nPath({str(self.root / 'nested-ran')!r}).touch(exist_ok=False)",
        )
        proc = self.invoke('-j', '3')
        if proc.returncode != 0:
            self.fail(proc.stdout + proc.stderr)
        pid_a = (self.root / 'testA').read_text(encoding='utf-8')
        pid_b = (self.root / 'test_b').read_text(encoding='utf-8')
        if pid_a == pid_b or not (self.root / 'nested-ran').exists():
            self.fail((pid_a, pid_b))
        if 'Ran 3 tests across 3/3 entries' not in proc.stdout:
            self.fail(proc.stdout)

    def test_chdir_inside_test_preserves_result_reporting(self):
        self.write_test('test_chdir.py', f"import os\nos.chdir({str(self.tests)!r})")
        proc = self.invoke('-j', '1')
        if proc.returncode != 0 or 'Ran 1 tests across 1/1 entries' not in proc.stdout:
            self.fail(proc.stdout + proc.stderr)

    def test_broken_package_import_and_early_exit_fail(self):
        broken = self.tests / 'broken_pkg'
        broken.mkdir()
        (broken / '__init__.py').write_text('raise ImportError("boom")\n', encoding='utf-8')
        self.write_test('test_early.py', 'import os\nos._exit(0)')
        proc = self.invoke('-j', '2')
        if proc.returncode == 0:
            self.fail(proc.stdout)
        for needle in ('Failed entries (2):', 'broken_pkg', 'test_early.py'):
            if needle not in proc.stdout:
                self.fail((needle, proc.stdout))

    def test_timeout_terminates_stalled_entry(self):
        self.write_test('test_fast.py', 'pass')
        self.write_test('test_slow.py', 'import time\ntime.sleep(30)')
        proc = self.invoke('-j', '2', '--timeout', '1')
        if proc.returncode == 0 or 'TIMEOUT' not in proc.stdout or 'test_slow.py' not in proc.stdout:
            self.fail(proc.stdout + proc.stderr)
