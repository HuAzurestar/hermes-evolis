import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import evolis.lifecycle as lifecycle
import evolis.lifecycle_payload as payload


class PayloadDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enter_temp()).resolve()
        self.plugin = self.root / '_plugin'
        self.fixture('_plugin/plugin.yaml', 'name: evolis\n')
        self.fixture('_plugin/__init__.py', 'from .pkg import service\n')
        self.fixture('_plugin/pkg/__init__.py', 'TOKEN = 42\n')
        self.fixture('_plugin/pkg/service.py', 'from . import TOKEN\nfrom ..first import load\n')
        self.fixture('first.py', 'def load():\n    from . import second\n    return second\n')
        self.fixture('second.py', 'from . import first\n')
        self.fixture('__init__.py', 'raise AssertionError("host")\n')
        self.fixture('unreferenced.py', '')

    def enter_temp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return tmp.name

    def fixture(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='utf-8')

    def test_nested_roots_and_transitive_lazy_imports_are_discovered_without_execution(self):
        self.fixture('_plugin/standalone.py', 'raise AssertionError("never import to discover")\n')
        self.fixture('_plugin/__pycache__/stray.py', '')
        self.fixture('_plugin/.cache/stray.py', '')
        expected = ('__init__.py', 'first.py', 'pkg/__init__.py', 'pkg/service.py',
                    'plugin.yaml', 'second.py', 'standalone.py')
        self.assertEqual(payload.discover_payload(self.plugin), expected)
        self.assertEqual(payload.discover_payload(self.plugin), expected)

    def test_source_layout_sibling_alternative(self):
        self.fixture('_plugin/__init__.py', 'try:\n    from .. import first\nexcept ImportError:\n    from . import first\n')
        self.assertIn('first.py', payload.discover_payload(self.plugin))

    def test_layered_dependencies_keep_flat_shim_and_skip_unreferenced_siblings(self):
        self.fixture('first.py', 'from .core.layer import first as _implementation\n')
        self.fixture('core/__init__.py', '')
        self.fixture('core/layer/__init__.py', '')
        self.fixture('core/layer/first.py', 'from ...second import load\n')
        self.fixture('second.py', '')
        self.fixture('core/layer/unreferenced.py', '')
        self.assertEqual(payload.discover_payload(self.plugin), (
            '__init__.py', 'core/__init__.py', 'core/layer/__init__.py', 'core/layer/first.py',
            'first.py', 'pkg/__init__.py', 'pkg/service.py', 'plugin.yaml', 'second.py',
        ))

    def test_nested_host_only_dependency_fails_closed(self):
        self.fixture('surfaces/__init__.py', '')
        self.fixture('surfaces/cli/__init__.py', '')
        self.fixture('first.py', 'from .surfaces import cli\n')
        with self.assertRaisesRegex(payload.LifecycleError, 'host-only.*surfaces/cli'):
            payload.discover_payload(self.plugin)

    def test_unresolved_and_host_imports_fail_closed(self):
        for name in ('missing_module', 'cli_next', 'dashboard_wake', 'lifecycle_future', 'updates',
                     'asset_install', 'query', 'tui_control', 'bootstrap', 'hermes_runtime'):
            with self.subTest(name=name):
                if name != 'missing_module':
                    self.fixture(name + '.py', '')
                self.fixture('second.py', f'from .{name} import something\n')
                with self.assertRaisesRegex(payload.LifecycleError, f'(unresolved|host-only).*{name}'):
                    payload.discover_payload(self.plugin)

    def test_nested_file_install_receipt_conflict_and_uninstall(self):
        files = payload.discover_payload(self.plugin)
        target = lifecycle.Installation(self.root / 'hermes', Path(sys.executable))
        nested = target.plugin / 'pkg/service.py'
        with patch.multiple(payload, PAYLOAD=self.plugin, FILES=files):
            target.copy_payload()
            payload._write_plugin_receipt(target.plugin, '0.2.20')
            receipt = target.plugin / payload.PLUGIN_RECEIPT
            prior = json.loads(receipt.read_bytes())
            self.assertIn('pkg/service.py', prior['files'])
            self.assertEqual(target.payload()[0], 'OK')
            expected = nested.read_bytes()
            nested.write_bytes(expected + b'# local edit\n')
            self.assertEqual(target.payload()[0], 'CONFLICT')
            with self.assertRaises(payload.LifecycleError):
                target.copy_payload()
            self.assertEqual(nested.read_bytes(), expected + b'# local edit\n')
            nested.write_bytes(expected)
            dirty = {**prior, 'files': {**prior['files'], 'pkg/../escape.py': '0' * 64}}
            receipt.write_text(json.dumps(dirty), encoding='utf-8')
            self.assertEqual(target.payload()[0], 'CONFLICT')
            receipt.write_text(json.dumps(prior), encoding='utf-8')
            user_file = nested.parent / 'notes.txt'
            user_file.write_bytes(b'not managed')
            target.remove_payload()
            self.assertFalse(nested.exists())
            self.assertFalse(receipt.exists())
            self.assertEqual(user_file.read_bytes(), b'not managed')

    def test_nested_redirect_rejected_before_copy(self):
        files = payload.discover_payload(self.plugin)
        target = lifecycle.Installation(self.root / 'hermes', Path(sys.executable))
        target.plugin.mkdir(parents=True)
        user = self.root / 'user'
        user.mkdir()
        try:
            (target.plugin / 'pkg').symlink_to(user, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f'symlink unavailable: {exc}')
        with patch.multiple(payload, PAYLOAD=self.plugin, FILES=files):
            self.assertEqual(target.payload()[0], 'CONFLICT')
            with self.assertRaisesRegex(payload.LifecycleError, 'redirected path'):
                target.copy_payload()
        self.assertEqual(list(user.iterdir()), [])
        self.assertFalse((target.plugin / '__init__.py').exists())

    def test_shipped_plugin_imports_without_host_package(self):
        target = lifecycle.Installation(self.root / 'hermes', Path(sys.executable))
        target.copy_payload()
        self.assertEqual(payload.FILES, tuple(sorted(set(payload.FILES))))
        self.assertFalse(any(Path(name).stem.startswith(('cli', 'dashboard', 'lifecycle')) for name in payload.FILES))
        script = '''
import importlib
import pathlib
import sys
plugin = pathlib.Path(sys.argv[1])
sys.path.insert(0, str(plugin.parent))
for source in sorted(plugin.rglob('*.py')):
    parts = source.relative_to(plugin).with_suffix('').parts
    if parts[-1] == '__init__':
        parts = parts[:-1]
    module = importlib.import_module('.'.join((plugin.name, *parts)))
    assert pathlib.Path(module.__file__).is_relative_to(plugin), module
'''
        result = subprocess.run([sys.executable, '-I', '-c', script, str(target.plugin)],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
