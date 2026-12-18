import io
import json
import shutil
import subprocess
import tempfile
import unittest
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

from scripts import quality_guard as guard


class QualityGuardTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        for path in guard.BASELINES.values():
            file = self.root / path
            file.parent.mkdir(exist_ok=True)
            file.touch()
        self.key = ('src/evolis/core/example.py', 'F821', 'Undefined name `x`', '')

    def snapshot(self):
        git = ['git', '-C', str(self.root)]
        subprocess.run([*git, 'init', '-q'], check=True)
        subprocess.run([*git, 'add', '.'], check=True)
        tree = subprocess.check_output([*git, 'write-tree'], text=True).strip()
        return subprocess.check_output([*git, '-c', 'user.name=Test', '-c', 'user.email=test@example.test',
                                       'commit-tree', tree, '-m', 'fixture'], text=True).strip()

    def write_baseline(self, tool, counts):
        (self.root / guard.BASELINES[tool]).write_text(guard.render_baseline(counts), encoding='utf-8')

    def run_check(self, keys=(), *, base_ref=None, prune=False):
        diagnostics = [guard.Diagnostic(key, 27 + i, 4) for i, key in enumerate(keys)]
        out = io.StringIO()
        collect = guard.collect

        def fixture(root, tool, args):
            if root != self.root:
                return collect(root, tool, args)  # Trusted replay must use the real analyzer.
            return diagnostics if tool == 'ruff' else []

        with redirect_stdout(out), redirect_stderr(out), patch.object(guard, 'collect', side_effect=fixture):
            result = guard.check(self.root, base_ref, prune=prune)
        return result, out.getvalue()

    def test_risk_counts_include_duplicates_and_trusted_net(self):
        path = self.key[0]
        old = Counter({(path, 'error:reportArgumentType', 'old', ''): 3})
        current = Counter({(path, 'warning:reportArgumentType', 'new', ''): 2,
                           (path, 'error:reportUnknownMemberType', 'unknown', ''): 4})
        lint = Counter({(path, code, 'msg', ''): 1 for code in ('I001', 'W292', 'C901', 'PLR2004', 'S603', 'S608')})
        output = io.StringIO()
        with redirect_stdout(output):
            guard.report_debt({'pyright': current, 'ruff': lint}, {'pyright': old})
        for expected in ('high=2 (net -1)', 'medium=3 (net +3)', 'low=6 (net +6)', 'other=1 (net +1)',
                         f'high {path}: warning:reportArgumentType x2'):
            self.assertIn(expected, output.getvalue())
        for name in guard.HIGH_RISK:
            self.assertEqual(guard.risk(f'error:{name}'), 'high')

    def test_last_high_risk_item_requires_permanent_retirement(self):
        for name in guard.HIGH_RISK:
            key = (self.key[0], f'error:{name}', 'message', '')
            before: Counter[guard.Key] = Counter({key: 2})
            self.write_baseline('pyright', before)
            self.assertTrue(guard.check_retirements(before, Counter({key: 1})))
            status, output = self.run_check(prune=True)
            self.assertEqual(status, 1)
            self.assertIn(f'register cleared {name}', output)
            text = (self.root / guard.BASELINES['pyright']).read_text()
            self.assertEqual(guard.load_baseline(text, 'working'), before)
            with patch.object(guard, 'non_baselinable', side_effect=lambda _, rule: rule.startswith('error:')):
                with redirect_stderr(io.StringIO()):
                    self.assertFalse(guard.check_retirements(before, Counter()))
            with patch.object(guard, 'non_baselinable', return_value=True):
                self.assertTrue(guard.check_retirements(before, Counter()))
                self.assertEqual(guard.load_baseline(text, 'old', historical=True), before)
                with self.assertRaisesRegex(guard.GuardError, 'non-baselinable'):
                    guard.load_baseline(text, 'working')

    @unittest.skipUnless(find_spec('ruff'), 'install .[quality] for Ruff integration tests')
    def test_same_number_cannot_move_to_a_different_comparison(self):
        source = self.root / self.key[0]
        source.parent.mkdir(parents=True)
        shutil.copyfile(guard.ROOT / 'pyproject.toml', self.root / 'pyproject.toml')

        def scan(name):
            source.write_text(f'def check({name}):\n    return {name} == 42  # noqa: PLR2004\n')
            rows = guard.collect(self.root, 'ruff', guard.commands()['ruff'])
            return next(row.key for row in rows if row.key[1] == 'PLR2004')

        old = scan('first')
        self.assertIn('first == 42', old[3])
        legacy = Counter({(*old[:3], ''): 1})
        (self.root / 'scripts').mkdir()
        (self.root / 'scripts/quality_guard.py').write_text('def initial_annotation_debt(): pass\n')
        self.write_baseline('ruff', legacy)
        ref = self.snapshot()
        new = scan('second')
        self.assertEqual(old[:3], new[:3])
        self.assertNotEqual(old[3], new[3])
        trusted = guard.trusted_baselines(self.root, ref)
        if trusted is None:
            self.fail('missing trusted baseline')
        self.assertEqual(trusted['ruff'], Counter({old: 1}))
        self.write_baseline('ruff', Counter({old: 1}))
        self.assertEqual(self.run_check([old], base_ref=ref)[0], 0)
        self.assertEqual(self.run_check([new], base_ref=ref, prune=True)[0], 1)
        self.write_baseline('ruff', Counter({new: 1}))
        status, output = self.run_check([new], base_ref=ref, prune=True)
        self.assertEqual(status, 1)
        self.assertIn('baseline additions versus trusted ref', output)
        with self.assertRaisesRegex(guard.GuardError, 'do not match'):
            guard.anchor_legacy_numbers(self.root, ref, Counter({(*old[:3], ''): 2}))

    def test_counts_and_identity_cannot_be_traded(self):
        self.write_baseline('ruff', Counter({self.key: 1}))
        self.assertEqual(self.run_check([self.key])[0], 0)  # Positions aren't part of identity.
        status, output = self.run_check([self.key, self.key])
        self.assertEqual(status, 1)
        self.assertIn('Undefined name `x`', output)
        replacement = (*self.key[:2], 'Undefined name `y`', '')
        status, output = self.run_check([replacement], prune=True)
        self.assertEqual(status, 1)
        self.assertIn('Undefined name `y`', output)
        self.assertIn('stale baseline entries', output)
        self.assertEqual((self.root / guard.BASELINES['ruff']).read_text(), guard.render_baseline(Counter({self.key: 1})))

    def test_prune_only_removes_stale_counts(self):
        self.write_baseline('ruff', Counter({self.key: 2}))
        self.assertEqual(self.run_check([self.key])[0], 1)
        self.assertEqual(self.run_check([self.key], prune=True)[0], 0)
        self.assertEqual(self.run_check([self.key])[0], 0)

    def test_trusted_baseline_rejects_added_matching_diagnostic(self):
        self.write_baseline('ruff', Counter({self.key: 2}))
        old = {'ruff': Counter({self.key: 1}), 'pyright': Counter()}
        with patch.object(guard, 'trusted_baselines', return_value=old) as trusted:
            status, output = self.run_check([self.key, self.key], base_ref='trusted')
        trusted.assert_called_once_with(self.root, 'trusted')
        self.assertEqual(status, 1)
        self.assertIn('baseline additions versus trusted ref', output)

    def test_trusted_git_read_bootstrap_and_partial_snapshot(self):
        def check(ls_tree):
            with patch.object(guard.subprocess, 'run', side_effect=[
                subprocess.CompletedProcess([], 0, stdout='test-sha\n'),
                subprocess.CompletedProcess([], 0, stdout=ls_tree),
            ]) as run:
                try:
                    return guard.trusted_baselines(self.root, 'trusted')
                finally:
                    self.assertEqual(run.call_args_list[0].args[0], [
                        'git', 'rev-parse', '--verify', '--end-of-options', 'trusted^{commit}',
                    ])

        self.assertIsNone(check(''))
        with self.assertRaisesRegex(guard.GuardError, 'incomplete trusted'):
            check(guard.BASELINES['ruff'] + '\n')

    def test_baseline_rejects_duplicate_invalid_and_storage_entries(self):
        row = guard.render_baseline(Counter({self.key: 1}))
        for text in (row + row, 'not-json', json.dumps([*self.key, False]),
                     json.dumps(['src/evolis/storage/bad.py', 'S608', 'SQL', '', 1])):
            with self.subTest(text=text), self.assertRaises(guard.GuardError):
                guard.load_baseline(text, 'test')

    def test_tool_failure_or_invalid_output_is_not_a_clean_run(self):
        for code, output in ((2, '[]'), (1, '[]'), (0, 'broken')):
            with self.subTest(code=code, output=output), patch.object(
                guard.subprocess, 'run', return_value=subprocess.CompletedProcess([], code, output, ''),
            ), self.assertRaises(guard.GuardError):
                guard.collect(self.root, 'ruff', [])

    def test_pyright_warning_cannot_be_hidden_by_successful_exit(self):
        path = self.root / self.key[0]
        report = {
            'generalDiagnostics': [{
                'severity': 'warning', 'file': str(path), 'message': 'type warning',
                'range': {'start': {'line': 0, 'character': 2}}, 'rule': 'reportExample',
            }],
            'summary': {'filesAnalyzed': 1, 'warningCount': 1, 'errorCount': 0, 'informationCount': 0},
        }
        with patch.object(guard.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, json.dumps(report), '')):
            diagnostics = guard.collect(self.root, 'pyright', [])
        self.assertEqual(diagnostics, [guard.Diagnostic((self.key[0], 'warning:reportExample', 'type warning', ''), 1, 3)])

    @unittest.skipUnless(find_spec('ruff'), 'install .[quality] for Ruff integration tests')
    def test_ruff_rejects_environment_aliases_outside_config_even_with_noqa(self):
        shutil.copyfile(guard.ROOT / 'pyproject.toml', self.root / 'pyproject.toml')
        fixture = (
            'import os as operating\n'
            'from os import getenv as lookup  # noqa: TID251\n'
            '\n'
            'environ = operating.environ  # noqa: TID251\n'
            'value = lookup("EVOLIS_FIXTURE")\n'
        )
        for relative in ('connectors/fixture.py', 'core/config/fixture.py'):
            path = self.root / guard.SOURCE / relative
            path.parent.mkdir(parents=True)
            path.write_text(fixture, encoding='utf-8')
        results = guard.collect(self.root, 'ruff', guard.commands()['ruff'])
        env_findings = [d for d in results if d.key[1] == 'TID251']
        self.assertEqual(len(env_findings), 2)
        self.assertEqual({d.key[0] for d in env_findings}, {'src/evolis/connectors/fixture.py'})
        self.assertTrue(all('# noqa:' in d.key[3] for d in env_findings))

    @unittest.skipUnless(find_spec('ruff'), 'install .[quality] for Ruff integration tests')
    def test_only_discovered_payload_can_mark_relocatable_import(self):
        shutil.copyfile(guard.ROOT / 'pyproject.toml', self.root / 'pyproject.toml')
        source = self.root / guard.SOURCE
        files = {
            '_plugin/__init__.py': 'from ..connectors import included\n',
            '_plugin/plugin.yaml': 'name: fixture\n',
            'connectors/__init__.py': '',
            'ports/__init__.py': '',
            'connectors/included.py': 'from .. import ports  # noqa: TID252 - relocatable Hermes payload\n'
                                      'from .. import ports as unmarked\n',
            'connectors/hostonly.py': 'from .. import ports  # noqa: TID252 - relocatable Hermes payload\n',
        }
        for name, text in files.items():
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding='utf-8')
        findings = guard.collect(self.root, 'ruff', guard.commands()['ruff'])
        remaining = {(d.key[0], d.line) for d in findings if d.key[1] == 'TID252'}
        self.assertNotIn(('src/evolis/connectors/included.py', 1), remaining)
        self.assertIn(('src/evolis/connectors/included.py', 2), remaining)
        self.assertIn(('src/evolis/connectors/hostonly.py', 1), remaining)

    @unittest.skipUnless(find_spec('ruff'), 'install .[quality] for Ruff integration tests')
    def test_ruff_safety_rules_and_storage_is_not_baselinable(self):
        shutil.copyfile(guard.ROOT / 'pyproject.toml', self.root / 'pyproject.toml')
        path = self.root / guard.STORAGE / 'fixture.py'
        path.parent.mkdir(parents=True)
        path.write_text(
            'import subprocess\n'
            '\n'
            'import yaml\n'
            '\n'
            'yaml.load("sample")\n'
            'subprocess.run("true", shell=True)\n'
            'print("sample")\n'
            'column = "name"\n'
            'query = f"SELECT {column} FROM sample"  # noqa: S608\n',
            encoding='utf-8',
        )
        keys = Counter(d.key for d in guard.collect(self.root, 'ruff', guard.commands()['ruff']))
        self.assertTrue({'S506', 'S602', 'S608', 'T201', 'TID251'} <= {key[1] for key in keys})
        with self.assertRaisesRegex(guard.GuardError, 'non-baselinable'):
            guard.load_baseline(guard.render_baseline(keys), 'test')

    @unittest.skipUnless(find_spec('ruff'), 'install .[quality] for Ruff integration tests')
    def test_any_scopes_and_nested_annotations(self):
        shutil.copyfile(guard.ROOT / 'pyproject.toml', self.root / 'pyproject.toml')
        fixture = (
            'from typing import Annotated, Any as Dynamic, Literal, TypeAlias\n'
            '\n'
            'def example(direct: Dynamic, nested: dict[str, Dynamic]) -> None:  # noqa: ANN401\n'
            '    count: int = len(nested)\n'
            '    assert direct is not None and count >= 0\n'
            '\n'
            'A: TypeAlias = dict[str, Dynamic]\n'
            'quoted: "list[Dynamic]" = []\n'
            'safe: Annotated[Literal["Dynamic"], "Dynamic"] = "Dynamic"\n'
        )
        for folder in ('ports', 'core', 'contracts', 'connectors'):
            path = self.root / guard.SOURCE / folder / 'fixture.py'
            path.parent.mkdir(parents=True)
            path.write_text(fixture, encoding='utf-8')
        native = guard.collect(self.root, 'ruff', guard.commands()['ruff'])
        direct = [d for d in native if d.key[1] == 'ANN401']
        nested = guard.annotation_findings(self.root, native)
        self.assertEqual({Path(d.key[0]).parent.name for d in direct}, {'ports', 'core', 'contracts'})
        self.assertEqual(len(direct), 3)
        for scope in guard.ANNOTATION_SCOPES:
            self.assertEqual({d.line for d in nested if Path(d.key[0]).is_relative_to(scope)}, {3, 7, 8})
        self.assertEqual(len(nested), 9)

    @unittest.skipUnless(find_spec('ruff'), 'install .[quality] for Ruff integration tests')
    def test_bootstrap_cannot_baseline_a_new_annotation(self):
        source = self.root / guard.ANNOTATION_SCOPES[0] / 'fixture.py'
        source.parent.mkdir(parents=True)
        original = 'from typing import Any\n\nold: list[Any] = []\n'
        source.write_text(original, encoding='utf-8')
        (self.root / 'scripts').mkdir()
        (self.root / 'scripts/quality_guard.py').write_text('# Old guard schema\n', encoding='utf-8')
        ref = self.snapshot()
        source.write_text(original + 'new: list[Any] = []\n', encoding='utf-8')
        trusted = guard.trusted_baselines(self.root, ref)['ruff']
        findings = guard.annotation_findings(self.root, [])
        counts = Counter(d.key for d in findings)
        self.assertEqual(trusted.total(), 1)
        self.assertEqual((counts - trusted).total(), 1)
        self.assertEqual((counts - trusted), Counter({findings[-1].key: 1}))

    @unittest.skipUnless(find_spec('pyright'), 'install .[quality] for Pyright integration tests')
    def test_pyright_strict_scope_and_basic_type_errors(self):
        shutil.copyfile(guard.ROOT / 'pyproject.toml', self.root / 'pyproject.toml')
        fixture = 'def echo(value):\n    return value\n\n\nnumber: int = "not an integer"\n'
        for folder in ('core', 'ports', 'connectors'):
            path = self.root / guard.SOURCE / folder / 'fixture.py'
            path.parent.mkdir(parents=True)
            path.write_text(fixture, encoding='utf-8')
        results = guard.collect(self.root, 'pyright', guard.commands()['pyright'])
        files_by_rule = {
            rule: {Path(d.key[0]).parent.name for d in results if d.key[1] == rule}
            for rule in ('error:reportMissingParameterType', 'error:reportAssignmentType')
        }
        self.assertEqual(files_by_rule['error:reportMissingParameterType'], {'core', 'ports'})
        self.assertEqual(files_by_rule['error:reportAssignmentType'], {'core', 'ports', 'connectors'})
