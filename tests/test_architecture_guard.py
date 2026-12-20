"""Regression tests for the source and import-graph architecture ratchets."""

# Keep the repository's unittest runner; these are pytest-specific suggestions.
# ruff: noqa: PT009, PT027

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts import architecture_guard as guard


def contract(edges: tuple[str, ...] = ()) -> str:
    return (
        '[importlinter]\nroot_package = evolis\n'
        '[importlinter:contract:five-layers]\nname = Test layers\ntype = layers\ncontainers = evolis\n'
        'layers =\n    surfaces\n    adapters : _plugin\n    workflows : train\n    connectors\n'
        '    core : ports : contracts : storage : assets\n'
        'unmatched_ignore_imports_alerting = error\n'
        'ignore_imports =\n' + ''.join(f'    {edge}\n' for edge in edges)
    )


class ArchitectureGuardTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source('', '')
        for row in guard.LAYERS:
            for layer in row:
                self.source(f'{layer}/__init__.py', '')

    def write(self, path: str, text: str) -> None:
        filename = self.root / path
        filename.parent.mkdir(parents=True, exist_ok=True)
        filename.write_text(text, encoding='utf-8')

    def source(self, path: str, text: str) -> None:
        self.write(f'{guard.SOURCE}/{path or "__init__.py"}', text)

    def test_reverse_ledger_includes_retired_sources_and_equal_count_swaps(self) -> None:
        prior = {'a -> b', 'c -> d'}
        actual = {'a -> x', 'a -> b'}
        self.assertEqual(guard.reverse_ledger(actual, prior, 'base'), [
            'Reverse imports vs base: 2 (net +0, added 1, removed 1)',
            '  a: 2 (net +1, added 1, removed 0)',
            '  c: 0 (net -1, added 0, removed 1)',
            '  + a -> x', '  - c -> d',
        ])

    def test_direction_and_relative_fromlist_in_nested_scopes(self) -> None:
        self.source('core/engine.py', 'from ..ports import protocol\n'
                    'if False:\n    from ..adapters import provider as host\n'
                    'def _call():\n    import evolis.surfaces.api\n')
        self.source('ports/protocol.py', '')
        self.source('adapters/provider.py', 'from ..core import engine\nfrom .._plugin import bridge\n')
        self.source('_plugin/bridge.py', '')
        self.source('surfaces/api.py', 'from ..core import engine\n')
        found = guard.scan(self.root)
        self.assertEqual(set(found.reverse), {
            'evolis.core.engine -> evolis.adapters.provider',
            'evolis.core.engine -> evolis.surfaces.api',
        })
        self.assertIn('engine.py:3:', found.reverse['evolis.core.engine -> evolis.adapters.provider'])
        self.assertEqual(found.invalid, [])

    def test_legacy_shim_cannot_hide_a_reverse_import(self) -> None:
        shim = ('import sys\nfrom .surfaces import endpoint as _implementation\n'
                'sys.modules[__name__] = _implementation\n')
        self.source('endpoint.py', shim)
        self.source('surfaces/endpoint.py', 'def _handle(): pass\n')
        self.source('core/worker.py', 'from ..endpoint import _handle as handle\n')
        found = guard.scan(self.root)
        self.assertEqual(set(found.reverse), {'evolis.core.worker -> evolis.surfaces.endpoint'})
        self.assertEqual(set(found.private), {'evolis.core.worker -> evolis.surfaces.endpoint:_handle'})
        self.assertEqual(found.linter_edges, {'evolis.core.worker -> evolis.endpoint'})
        self.source('endpoint.py', shim + 'def _new_implementation(): pass\n')
        self.assertIn('must live in one of the five layers', guard.scan(self.root).invalid[0])

    def test_private_keys_are_per_symbol_even_inside_the_same_layer(self) -> None:
        self.source('core/impl.py', 'def _old(): pass\ndef _new(): pass\n')
        self.source('core/user.py', 'from .impl import _old as caller\nfrom uuid import _external\n')
        baseline = guard.scan(self.root).baseline()
        self.source('core/user.py', '# line shifted\nfrom .impl import _old as caller\n')
        self.assertEqual(guard.check_current(guard.scan(self.root), baseline), [])
        self.source('core/user.py', 'from .impl import _new as caller\n')
        errors = guard.check_current(guard.scan(self.root), baseline)
        self.assertTrue(any('private import evolis.core.user -> evolis.core.impl:_new' in e for e in errors))
        self.assertTrue(any('remove stale baseline entry' in e and ':_old' in e for e in errors))

    def test_duplicate_private_binding_cannot_reuse_an_allowance(self) -> None:
        self.source('core/impl.py', 'def _old(): pass\n')
        self.source('core/user.py', 'from .impl import _old\n')
        baseline = guard.scan(self.root).baseline()
        self.source('core/user.py', 'from .impl import _old\nfrom .impl import _old as again\n')
        errors = guard.check_current(guard.scan(self.root), baseline)
        self.assertEqual(len(errors), 1)
        self.assertIn('private import evolis.core.user -> evolis.core.impl:_old #2', errors[0])

    def test_public_api_requires_module_level_all(self) -> None:
        self.source('core/plain.py', 'from pathlib import Path\ndef _helper(): pass\n')
        self.source('core/public.py', 'async def compute(): pass\nRESULT = 1\n')
        self.source('core/export.py', 'from pathlib import Path as Path\n')
        found = guard.scan(self.root)
        self.assertEqual(set(found.missing_all), {'src/evolis/core/public.py', 'src/evolis/core/export.py'})
        self.source('core/public.py', 'async def compute(): pass\n__all__: list[str]\n')
        self.source('core/export.py', 'from pathlib import Path as Path\n__all__ = ["Path"]\n')
        self.assertEqual(set(guard.scan(self.root).missing_all), {'src/evolis/core/public.py'})

    def test_fresh_file_boundary_and_oversized_file_ratchet(self) -> None:
        path = 'tests/test_example.py'
        self.write(path, '# line\n' * guard.MAX_LINES)
        empty = guard.scan(self.root).baseline()
        self.assertEqual(empty['oversized_files'], {})
        self.write(path, '# line\n' * (guard.MAX_LINES + 2))
        found = guard.scan(self.root)
        self.assertIn(f'{path}: 502 lines exceeds ceiling of 500', guard.check_current(found, empty))
        baseline = found.baseline()
        self.write(path, '# line\n' * (guard.MAX_LINES + 3))
        self.assertIn(f'{path}: 503 lines exceeds ceiling of 502', guard.check_current(guard.scan(self.root), baseline))
        self.write(path, '# line\n' * (guard.MAX_LINES + 1))
        found = guard.scan(self.root)
        self.assertIn(f'{path}: tighten oversized baseline from 502 to 501 lines', guard.check_current(found, baseline))
        self.assertEqual(guard.check_current(found, found.baseline()), [])
        self.write(path, '# line\n' * guard.MAX_LINES)
        self.assertIn('remove stale oversized baseline entry', guard.check_current(guard.scan(self.root), baseline)[0])

    def test_underscore_module_and_package_ratchet(self) -> None:
        legacy = guard.scan(self.root).baseline()
        self.assertEqual(legacy['underscore_paths'], ['src/evolis/_plugin'])
        self.source('core/__main__.py', '')
        self.source('core/good/__init__.py', '')
        self.assertEqual(guard.check_current(guard.scan(self.root), legacy), [])
        self.source('core/_foo.py', '')
        self.source('core/_nested/__init__.py', '')
        self.source('core/_nested/tool.py', '')
        self.source('core/__custom__.py', '')
        self.source('_plugin/_new.py', '')
        found = guard.scan(self.root)
        paths = {'src/evolis/core/_foo.py', 'src/evolis/core/_nested',
                 'src/evolis/core/__custom__.py', 'src/evolis/_plugin/_new.py'}
        self.assertEqual(set(found.underscore_paths), paths | {'src/evolis/_plugin'})
        self.assertEqual(len(guard.check_current(found, legacy)), len(paths))
        shutil.rmtree(self.root / guard.SOURCE / '_plugin')
        errors = guard.check_current(guard.scan(self.root), legacy)
        self.assertIn('underscore_paths: remove stale baseline entry src/evolis/_plugin', errors)

    def test_underscore_bootstrap_allows_only_the_tracked_legacy_plugin(self) -> None:
        guard.git(self.root, 'init', '-q')
        baseline = guard.scan(self.root).baseline()
        old = {key: value for key, value in baseline.items() if key != 'underscore_paths'}
        self.write(guard.BASELINE, json.dumps(old))
        self.write(guard.LINTER, contract())
        ref = self.snapshot()
        config = guard.linter_settings(contract())
        self.assertEqual(guard.check_base(self.root, ref, baseline, config), ([], []))
        baseline['underscore_paths'].append('src/evolis/core/_foo.py')
        errors, _ = guard.check_base(self.root, ref, baseline, config)
        self.assertEqual(len(errors), 1)
        self.assertIn('src/evolis/core/_foo.py', errors[0])
        baseline['underscore_paths'] = []
        self.write(guard.BASELINE, json.dumps(baseline))
        self.assertEqual(len(guard.check_base(self.root, self.snapshot(), guard.scan(self.root).baseline(), config)[0]), 1)

    def test_invalid_linter_settings_cannot_turn_off_direction_checks(self) -> None:
        cases = (
            contract(('evolis.core.* -> evolis.surfaces.api',)),
            contract().replace('adapters : _plugin', '(adapters) : _plugin'),
            contract().replace('alerting = error', 'alerting = warn'),
        )
        for config in cases:
            with self.subTest(config=config), self.assertRaises(ValueError):
                guard.linter_settings(config)

    def test_linter_exceptions_must_match_current_reverse_edges(self) -> None:
        self.source('core/worker.py', 'from ..surfaces import endpoint\n')
        self.source('surfaces/endpoint.py', 'from ..core import worker\n')
        forward = 'evolis.surfaces.endpoint -> evolis.core.worker'
        reverse = 'evolis.core.worker -> evolis.surfaces.endpoint'
        found = guard.scan(self.root)
        self.assertEqual(guard.check_linter_edges(found, {reverse}), [])
        self.assertEqual(guard.check_linter_edges(found, {forward}), [
            f'{guard.LINTER}: unlisted reverse edge {reverse}',
            f'{guard.LINTER}: remove stale or non-reverse exception {forward}',
        ])

    def snapshot(self) -> str:
        guard.git(self.root, 'add', '.')
        tree = guard.git(self.root, 'write-tree').strip()
        return guard.git(self.root, '-c', 'user.name=Test', '-c', 'user.email=test@example.test',
                         'commit-tree', tree, '-m', 'test fixture').strip()

    def test_base_ref_bootstrap_and_missing_ref_fail_closed(self) -> None:
        guard.git(self.root, 'init', '-q')
        ref = self.snapshot()
        baseline = guard.scan(self.root).baseline()
        errors, notes = guard.check_base(self.root, ref, baseline, guard.linter_settings(contract()))
        self.assertEqual(errors, [])
        self.assertEqual(len(notes), 2)
        with self.assertRaises(ValueError):
            guard.check_base(self.root, 'does-not-exist', baseline, guard.linter_settings(contract()))

    def test_train_layer_extension_is_one_way_and_preserves_exception_ratchet(self) -> None:
        guard.git(self.root, 'init', '-q')
        old = contract().replace('workflows : train', 'workflows')
        self.write(guard.LINTER, old)
        ref = self.snapshot()
        baseline = guard.scan(self.root).baseline()
        with self.assertRaises(ValueError):
            guard.linter_settings(old)
        self.assertFalse(guard.check_base(self.root, ref, baseline, guard.linter_settings(contract()))[0])
        edge = 'evolis.core.example -> evolis.train.graph'
        errors, _ = guard.check_base(self.root, ref, baseline, guard.linter_settings(contract((edge,))))
        self.assertTrue(any('new exception' in message for message in errors))
        self.source('core/example.py', 'from ..train import graph\n')
        self.source('train/graph.py', '')
        self.assertIn(edge, guard.scan(self.root).linter_edges)

    def test_base_ref_disallows_forged_baseline_and_linter_edge(self) -> None:
        guard.git(self.root, 'init', '-q')
        path = 'tests/test_old.py'
        self.write(path, '# line\n' * (guard.MAX_LINES + 2))
        self.source('core/consumer.py', 'from ..surfaces import one\n')
        self.source('surfaces/one.py', '')
        self.source('surfaces/two.py', 'def _hidden(): pass\n')
        old = guard.scan(self.root)
        self.write(guard.BASELINE, json.dumps(old.baseline()))
        self.write(guard.LINTER, contract(tuple(old.linter_edges)))
        ref = self.snapshot()
        self.write(path, '# line\n' * (guard.MAX_LINES + 3))
        self.source('core/consumer.py', 'from ..surfaces.two import _hidden\nAPI = 1\n')
        new = guard.scan(self.root)
        forged = new.baseline()
        config = guard.linter_settings(contract(tuple(new.linter_edges)))
        self.assertEqual(guard.check_current(new, forged), [])
        errors, notes = guard.check_base(self.root, ref, forged, config, actual=set(new.reverse))
        self.assertIn('  evolis.core.consumer: 1 (net +0, added 1, removed 1)', notes)
        self.assertIn('  + evolis.core.consumer -> evolis.surfaces.two', notes)
        self.assertIn('  - evolis.core.consumer -> evolis.surfaces.one', notes)
        self.assertEqual(len(errors), 5)
        for label in ('reverse_imports', 'private_imports', 'missing_all', 'ceiling grew', 'new exception'):
            with self.subTest(label=label):
                self.assertTrue(any(label in message for message in errors))
        self.write(path, '# line\n' * (guard.MAX_LINES + 1))
        self.source('core/consumer.py', '')
        clean = guard.scan(self.root).baseline()
        self.assertEqual(guard.check_base(self.root, ref, clean, guard.linter_settings(contract())), ([], []))

    def test_import_linter_rejects_reverse_dependency_via_legacy_root(self) -> None:
        executable = shutil.which('lint-imports')
        if executable is None:
            self.skipTest('import-linter not installed')
        self.write(guard.LINTER, contract())
        self.source('surfaces/endpoint.py', '')
        self.source('endpoint.py', 'from .surfaces import endpoint\n')
        run = [executable, '--config', '../.importlinter', '--no-cache']
        env = {**os.environ, 'PYTHONPATH': '.'}  # noqa: TID251
        cwd = self.root / 'src'
        good = subprocess.run(run, cwd=cwd, env=env, capture_output=True, text=True, check=False)  # noqa: S603
        self.assertEqual(good.returncode, 0, good.stdout + good.stderr)
        self.source('core/worker.py', 'from .. import endpoint\n')
        bad = subprocess.run(run, cwd=cwd, env=env, capture_output=True, text=True, check=False)  # noqa: S603
        self.assertEqual(bad.returncode, 1, bad.stdout + bad.stderr)
        self.assertIn('BROKEN', bad.stdout)
        self.assertIn('evolis.surfaces.endpoint', bad.stdout)
