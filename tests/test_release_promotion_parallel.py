"""Exercise the real supervisor and workers without building a nested wheel in every test."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from evolis.connectors.git.workspace import WorkspaceError
from evolis.gateway import promotion_test_process as process
from evolis.workflows.release_promote import promotion_suite
from evolis.workflows.release_promote import release_promotion as promotion


class ParallelPromotionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.checkout = self.root / 'candidate'
        self.tests = self.checkout / 'tests'
        self.tests.mkdir(parents=True)

    def module(self, name, body):
        path = self.tests / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('import unittest\nclass Probe(unittest.TestCase):\n    def test_run(self):\n' +
                        ''.join(f'        {line}\n' for line in body.splitlines()), encoding='utf-8')

    def execute(self, cpus, *, debug=False, budget=30):
        # Replace only uv's environment setup. The real supervisor still starts independent interpreters.
        command = promotion.DEBUG_TEST_COMMAND if debug else promotion.TEST_COMMAND
        direct = (sys.executable, *command[command.index('python') + 1:])
        with (patch.object(process, 'COMMAND', direct), patch.object(process, 'TIMEOUT', budget),
              patch.object(os, 'cpu_count', return_value=cpus)):
            groups = promotion_suite.shards(self.tests)
            process.run_suite(self.checkout, Path(promotion_suite.__file__), groups, direct, {})
        return groups

    def test_parallel_files_execute_once_including_packages_and_nonunderscore_names(self):
        for name, other in [('testA', 'test_b'), ('test_b', 'testA')]:
            self.module(name + '.py', f"""import os, time
from pathlib import Path
Path('{name}').write_text(str(os.getpid()))
for _ in range(200):
    if Path('{other}').exists():
        break
    time.sleep(.02)
else:
    self.fail('workers did not overlap')""")
        (self.tests / 'nested').mkdir()
        (self.tests / 'nested/__init__.py').touch()
        self.module('nested/test_more.py', "from pathlib import Path\nPath('nested-ran').touch(exist_ok=False)")
        groups = self.execute(2, debug=True)
        self.assertEqual(groups, [['testA.py', 'nested'], ['test_b.py']])
        self.assertNotEqual((self.checkout / 'testA').read_text(), (self.checkout / 'test_b').read_text())
        self.assertTrue((self.checkout / 'nested-ran').exists())
        self.assertIn('nested.test_more', (self.root / 'shard-0.log').read_text())
        self.assertEqual(process.shard_diagnostics(self.root), [])

    def test_single_cpu_fallback_and_conservative_cap(self):
        for index in range(7):
            self.module(f'test_{index}.py', 'pass')
        with patch.object(os, 'cpu_count', return_value=64):
            self.assertEqual(len(promotion_suite.shards(self.tests)), 4)
        self.assertEqual(len(self.execute(None)), 1)
        self.assertIn('Ran 7 tests', (self.root / 'shard-0.log').read_text())

    def test_loader_diagnostics_accept_legacy_and_qualified_names(self):
        for name in ('test_b', 'broken_pkg', 'nested.broken_pkg'):
            for suffix in ('', '.' + name):
                with self.subTest(name=name, suffix=suffix):
                    stderr = f'ERROR: {name} (unittest.loader._FailedTest{suffix})'.encode()
                    error = subprocess.CalledProcessError(1, [], stderr=stderr)
                    message = promotion._test_failure_summary(error)
                    self.assertIn(f'Failing tests: import {name}.', message)
                    self.assertNotIn('_FailedTest', message)

    def test_non_test_package_load_error_blocks_and_names_package(self):
        package = self.tests / 'broken_pkg'
        package.mkdir()
        (package / '__init__.py').write_text('raise ImportError("private-value")', encoding='utf-8')
        with self.assertRaises(subprocess.CalledProcessError) as caught:
            self.execute(1)
        message = promotion._test_failure_summary(caught.exception, process.shard_diagnostics(self.root))
        self.assertIn('Failing tests: import broken_pkg.', message)
        self.assertNotIn('private-value', message)

    def test_worker_progress_and_completion_survive_changed_directory(self):
        self.module('test_a.py', "import os\nos.chdir('tests')")
        self.module('test_b.py', 'pass')
        self.execute(1)
        self.assertIn('test_b.Probe', (self.root / 'shard-0.cases').read_text())
        self.assertTrue((self.root / 'shard-0.done').is_file())
        self.assertFalse((self.checkout / 'shard-0.cases').exists())

    def test_multiple_errors_and_load_failure_in_shard_order(self):
        self.module('test_a.py', "self.fail('private-trace' * 10000)")
        (self.tests / 'test_b.py').write_text('raise ImportError("private-import")')
        self.module('test_c.py', "raise RuntimeError('private-error')")
        with self.assertRaises(subprocess.CalledProcessError) as caught:
            self.execute(3)
        message = promotion._test_failure_summary(caught.exception, process.shard_diagnostics(self.root))
        labels = ['test_a.Probe.test_run', 'import test_b', 'test_c.Probe.test_run']
        self.assertEqual(sorted(labels, key=message.index), labels)
        self.assertNotIn('private', message)

    def test_early_zero_exit_is_not_a_successful_shard(self):
        self.module('test_early.py', 'import os\nos._exit(0)')
        with self.assertRaises(subprocess.CalledProcessError):
            self.execute(1)
        self.assertEqual(process.shard_diagnostics(self.root)[0][1], 'failed')

    def test_shared_deadline_reports_only_unfinished_shards_and_last_cases(self):
        self.module('test_done.py', 'pass')
        for name in ('one', 'two'):
            self.module(f'test_{name}.py', "import sys, time\nsys.stderr.write('noise' * 20000)\ntime.sleep(30)")
        with self.assertRaises(subprocess.SubprocessError) as caught:
            self.execute(3, budget=5)
        message = promotion._test_failure_summary(caught.exception, process.shard_diagnostics(self.root))
        self.assertIn('Running shards: shard-1, shard-2.', message)
        self.assertNotIn('test_done', message)
        for name in ('one', 'two'):
            self.assertIn(f'Last test reported: test_{name}.Probe.test_run.', message)

    def test_outer_timeout_preserves_safe_tail_and_isolated_command(self):
        error = subprocess.TimeoutExpired([], 1500, stderr=b'private\ntest_last (test_x.Probe.test_last) ... ')
        with (patch.object(promotion, '_git'), patch.object(subprocess, 'run', side_effect=error) as run,
              self.assertRaises(WorkspaceError) as caught):
            promotion.test_candidate('.', 'fixture')
        run.assert_called_once()
        self.assertEqual(run.call_args.kwargs['timeout'], 1500)
        self.assertIn('--isolated', run.call_args.args[0])
        self.assertIn('1500s', str(caught.exception))
        self.assertIn('test_x.Probe.test_last', str(caught.exception))
        self.assertNotIn('private', str(caught.exception))
