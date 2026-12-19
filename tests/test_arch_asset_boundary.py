"""POLA-247: constrain symbols on the remaining asset lifecycle exceptions."""

# unittest discovery is the repository's CI runner, not pytest.
# ruff: noqa: PT009, PT027

import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import architecture_guard as guard

from evolis.adapters.hermes import lifecycle, lifecycle_payload
from evolis.core import profile_files
from evolis.core.assets import asset_install


class AssetBoundaryTests(unittest.TestCase):
    def test_lifecycle_exceptions_are_symbol_limited(self) -> None:
        modules = guard.read_modules(Path(__file__).resolve().parents[1])
        source = modules['evolis.core.assets.asset_install']
        targets = {'evolis.adapters.hermes.lifecycle', 'evolis.adapters.hermes.lifecycle_payload'}
        bindings = []
        for edge in guard.imports(source, modules):
            target = edge.target
            if target in modules:
                target = guard.shim_target(modules[target], modules) or target
            if target in targets:
                bindings.append((target, edge.member))
        self.assertCountEqual(bindings, [
            ('evolis.adapters.hermes.lifecycle', 'lifecycle'),
            ('evolis.adapters.hermes.lifecycle_payload', '_version'),
        ])

    def test_shared_error_and_redirect_rejection(self) -> None:
        for module in (profile_files, lifecycle, lifecycle_payload):
            for name in ('LifecycleError', 'child', 'atomic_write'):
                self.assertIs(getattr(module, name), getattr(asset_install, name))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            try:
                (root / 'redirect').symlink_to(root / 'missing')
            except PermissionError:
                self.skipTest('Creating symlinks is not permitted on this host')
            with self.assertRaises(lifecycle.LifecycleError) as error:
                asset_install.child(root, 'redirect')
            self.assertIs(type(error.exception), lifecycle_payload.LifecycleError)
            self.assertEqual(str(error.exception), f"refusing redirected path: {root / 'redirect'}")

    def test_replace_failure_cleans_up_and_preserves_original(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            path = asset_install.child(root, 'assets.json')
            path.write_bytes(b'old')
            path.chmod(0o640)
            mode = stat.S_IMODE(path.stat().st_mode)
            with patch.object(Path, 'replace', side_effect=PermissionError), self.assertRaises(PermissionError):
                asset_install.atomic_write(path, b'new')
            self.assertEqual(list(root.iterdir()), [path])
            self.assertEqual(path.read_bytes(), b'old')
            lifecycle_payload.atomic_write(path, b'new')
            self.assertEqual(path.read_bytes(), b'new')
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)
