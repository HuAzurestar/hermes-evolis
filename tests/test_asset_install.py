from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from evolis.asset_install import AssetManager, _catalog
from evolis.cli import main
from evolis.lifecycle import Installation, LifecycleError, OWNER, payload_bytes
from evolis.workflow import WorkflowLoadError


class AssetInstallTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.target = Installation(self.root, Path(sys.executable))
        self.home = self.target.home
        self.home.mkdir(parents=True)
        self.target.marker.write_bytes(OWNER)
        self.target.config.write_bytes(b'{}\n')
        for part in ('workflow', 'task', 'evolis'):
            (self.home / part).mkdir()
        self.catalog = _catalog()
        self.manager = AssetManager(self.home, self.catalog, '1.0')
        self.workflow = self.home / 'workflow' / 'verify-only.yaml'
        self.task = self.home / 'task' / 'verify-change.yaml'

    def test_math_paper_preview_shows_default_landing(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.manager.preview('math-paper')
        self.assertIn('  paper-landing:', out.getvalue())
        self.assertIn('depends on: review', out.getvalue())
        self.assertFalse(self.manager.manifest.exists())

    def test_add_reentrant_and_read_only_preview(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.manager.list()
            self.manager.preview('verify-only')
        self.assertIn('verify-only: available', out.getvalue())
        self.assertIn('depends on: prepare', out.getvalue())
        self.assertFalse(self.manager.manifest.exists())
        self.assertFalse(self.workflow.exists())
        self.manager.mutate('add', 'verify-only')
        files = (self.manager.manifest, self.workflow, self.task)
        snapshot = [(p.read_bytes(), p.stat().st_mtime_ns) for p in files]
        self.manager.mutate('add', 'verify-only')
        self.assertEqual([(p.read_bytes(), p.stat().st_mtime_ns) for p in files], snapshot)
        self.assertEqual(json.loads(snapshot[0][0])['workflow']['verify-only']['version'], '1.0')

    def test_same_name_not_adopted_even_with_identical_bytes(self):
        self.workflow.write_bytes(self.catalog['workflow']['verify-only'])
        with self.assertRaisesRegex(LifecycleError, 'asset conflict'):
            self.manager.mutate('add', 'verify-only')
        self.assertFalse(self.task.exists())
        self.assertFalse(self.manager.manifest.exists())

    def test_casefold_collision_rejected(self):
        (self.workflow.parent / 'Verify-Only.yaml').write_bytes(b'foreign')
        with self.assertRaisesRegex(LifecycleError, 'differs only in case'):
            self.manager.mutate('add', 'verify-only')
        self.assertFalse(self.task.exists())

    def test_upgrade_tracks_version_and_does_not_overwrite_edited_files(self):
        self.manager.mutate('add', 'verify-only')
        updated = self.catalog['task']['verify-change'] + b'# new package\n'
        self.catalog['task']['verify-change'] = updated
        new = AssetManager(self.home, self.catalog, '1.1')
        with self.assertRaisesRegex(LifecycleError, 'update required'):
            new.mutate('add', 'verify-only')
        new.mutate('upgrade', 'verify-only')
        self.assertEqual(self.task.read_bytes(), updated)
        self.assertEqual(json.loads(new.manifest.read_bytes())['workflow']['verify-only']['version'], '1.1')
        self.task.write_bytes(updated + b'# manual\n')
        manifest = new.manifest.read_bytes()
        for action in ('add', 'upgrade'):
            with self.assertRaisesRegex(LifecycleError, 'asset conflict'):
                new.mutate(action, 'verify-only')
        self.assertEqual(self.task.read_bytes(), updated + b'# manual\n')
        self.assertEqual(new.manifest.read_bytes(), manifest)

    def test_remove_preserves_shared_and_locally_edited_tasks(self):
        self.manager.mutate('add', 'verify-only')
        other = self.workflow.parent / 'operator-workflow.yaml'
        other.write_bytes(b'schema: evolis.workflow/v1\nid: operator-workflow\n'
                          b'tasks: [{id: checked, uses: verify-change, rely: []}]\n')
        summary = self.task.with_name('verify-summary.yaml')
        summary.write_bytes(summary.read_bytes() + b'# local edit\n')
        self.manager.mutate('remove', 'verify-only')
        self.assertFalse(self.workflow.exists())
        self.assertFalse(self.task.with_name('verify-workspace.yaml').exists())
        self.assertTrue(self.task.exists())
        self.assertIn(b'# local edit', summary.read_bytes())
        self.assertTrue(other.exists())
        before = self.manager.manifest.read_bytes()
        self.manager.mutate('remove', 'verify-only')
        self.assertEqual(self.manager.manifest.read_bytes(), before)

    def test_remove_refuses_uncertain_references_and_modified_workflow(self):
        self.manager.mutate('add', 'verify-only')
        other = self.workflow.parent / 'other.yaml'
        other.write_bytes(b'not a definition')
        with self.assertRaises(WorkflowLoadError):
            self.manager.mutate('remove', 'verify-only')
        self.assertTrue(self.workflow.exists())
        self.assertTrue(self.task.exists())
        other.unlink()
        self.workflow.write_bytes(self.workflow.read_bytes() + b'# hand edit\n')
        with self.assertRaisesRegex(LifecycleError, 'locally modified'):
            self.manager.mutate('remove', 'verify-only')
        self.assertTrue(self.workflow.exists())

    def test_explicit_configuration_is_validated_and_protected(self):
        self.manager.mutate('add', 'verify-only')
        source = self.root / 'new.yaml'
        source.write_bytes(self.workflow.read_bytes().replace(b'rely: []}', b'rely: [], hint: operator}'))
        self.manager.mutate('configure', 'verify-only', source)
        self.assertEqual(self.workflow.read_bytes(), source.read_bytes())
        with self.assertRaisesRegex(LifecycleError, 'asset conflict'):
            self.manager.mutate('upgrade', 'verify-only')
        self.manager.mutate('remove', 'verify-only')
        self.assertFalse(self.workflow.exists())

    def test_unregistered_tool_rejected_without_copying_any_card(self):
        original = self.catalog['task']['verify-change']
        self.catalog['task']['verify-change'] = original.replace(b'tools: []', b'tools: [{ref: not_registered}]')
        with self.assertRaisesRegex(WorkflowLoadError, 'not_registered'):
            self.manager.mutate('add', 'verify-only')
        self.assertEqual(list(self.task.parent.iterdir()), [])
        self.assertFalse(self.workflow.exists())

    def test_manifest_write_failure_rolls_back_own_file_writes(self):
        with patch('evolis.asset_install.atomic_write', side_effect=OSError('fixture write failure')):
            with self.assertRaisesRegex(OSError, 'fixture write failure'):
                self.manager.mutate('add', 'verify-only')
        self.assertFalse(self.workflow.exists())
        self.assertFalse(self.manager.manifest.exists())
        self.assertEqual(list(self.task.parent.iterdir()), [])

    def test_real_cli_entry_picks_profile_and_keeps_bare_install_opt_in(self):
        out = io.StringIO()
        with patch.dict('os.environ', {'HERMES_PYTHON': sys.executable}), patch(
                'evolis.lifecycle.resolve_root', return_value=self.root), redirect_stdout(out), redirect_stderr(out):
            self.assertEqual(main(['install']), 0, out.getvalue())
            self.assertFalse(self.workflow.exists())
            self.assertEqual(main(['install', '--add-asset', 'verify-only']), 0, out.getvalue())
            self.assertEqual(main(['workflow', 'list', '--profile-root', str(self.home)]), 0, out.getvalue())
            self.assertEqual(main(['install', '--remove-asset', 'verify-only']), 0, out.getvalue())
        self.assertIn('verify-only', out.getvalue())
        self.assertFalse(self.workflow.exists())
        self.assertEqual((self.target.plugin / 'checkout.py').read_bytes(), payload_bytes('checkout.py'))
