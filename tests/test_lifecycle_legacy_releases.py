"""Exercise exact pre-receipt payloads from the release CI Git history."""

import ast
from contextlib import redirect_stdout
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from evolis.lifecycle import Installation, OWNER, lifecycle
from evolis.lifecycle_legacy import is_legacy_payload
from evolis.lifecycle_payload import FILES, PLUGIN_RECEIPT


REPO = Path(__file__).resolve().parents[1]
# Pin the released commits, not mutable local tag names or working-tree EOLs.
RELEASES = {
    '0.1.1': '12c8addf09ca014ef49d345decb742cd867ab045',
    '0.2': '3e8341260c314c7630ee1994455efa5027339afd',
    '0.2.1': 'e031765767f84145bf957d8585ffd1ce23498e60',
    '0.2.2': 'd239825d07bf7dc76d4b3953dad9f9a457b2e4aa',
    '0.2.3': '841c110b5a15095f2b03248936da0cba227b0ae6',
    '0.2.4': '0364592c99d41c400244efc55c6bbcb1e11b5d21',
    '0.2.5': '5b06bbd7e73a0a83c20cc48b3d314e2f37b4e5be',
    '0.2.6': 'd620fcb2d0f95bdc19b51a5f9205bd65b9bd84e5',
    '0.2.7': '7727a625ee89ec8676402c1e4ca123622699f98b',
    '0.2.8': 'd0cbf78a9f9e8e38e40ce587f96b70f245a665fa',
}


def git(*args):
    return subprocess.run(['git', *args], cwd=REPO, capture_output=True, timeout=15)


def released_files(commit):
    def blob(path):
        result = git('show', f'{commit}:src/evolis/{path}')
        result.check_returncode()
        return result.stdout

    tree = ast.parse(blob('lifecycle.py'))
    files = next(ast.literal_eval(node.value) for node in tree.body
                 if isinstance(node, ast.Assign) and any(
                     isinstance(target, ast.Name) and target.id == 'FILES' for target in node.targets))
    return {name: blob('_plugin/' + name if name in ('__init__.py', 'plugin.yaml') else name)
            for name in files}


class LegacyReleaseUpgradeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        missing = (not shutil.which('git') or not (REPO / '.git').exists() or any(
            git('cat-file', '-e', f'{commit}^{{commit}}').returncode for commit in RELEASES.values()))
        if missing:
            reason = 'legacy-release tests require the 0.1.1–0.2.8 Git objects (fetch release history)'
            if os.environ.get('CI') == 'true':
                raise AssertionError(reason)
            raise unittest.SkipTest(reason)
        cls.releases = {version: released_files(commit) for version, commit in RELEASES.items()}

    def invoke(self, command, target, expected):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            result = lifecycle(command, target)
        self.assertEqual(result, expected, stdout.getvalue())
        return stdout.getvalue()

    def seed(self, root, files, eol):
        target = Installation(root, Path(sys.executable))
        target.plugin.mkdir(parents=True)
        target.marker.write_bytes(OWNER)
        target.config.write_text('model: test\n', encoding='utf-8')
        for name, data in files.items():
            self.assertNotIn(b'\r', data, name)
            (target.plugin / name).write_bytes(data.replace(b'\n', eol))
        self.assertFalse((target.plugin / PLUGIN_RECEIPT).exists())
        return target

    def test_all_pre_receipt_releases_upgrade_in_both_checkout_styles(self):
        for version, files in self.releases.items():
            for eol in (b'\n', b'\r\n'):
                with self.subTest(version=version, eol=eol), TemporaryDirectory() as tmp:
                    target = self.seed(Path(tmp).resolve(), files, eol)
                    missing = [name for name, data in files.items() if name in FILES
                               and not is_legacy_payload(name, sha256(data.replace(b'\n', eol)).hexdigest())]
                    self.assertEqual(missing, [], 'release files missing exact-byte recognition')
                    self.assertNotIn('CONFLICT', self.invoke('install', target, 0))
                    self.assertNotIn('CONFLICT', self.invoke('doctor', target, 0))
                    receipt = json.loads((target.plugin / PLUGIN_RECEIPT).read_bytes())
                    self.assertEqual(receipt['schema'], 'evolis.plugin-version/v1')
                    self.assertEqual(set(receipt['files']), set(FILES))

    def test_edited_pre_receipt_plugin_is_not_overwritten(self):
        for version in ('0.2', '0.2.8'):
            for eol in (b'\n', b'\r\n'):
                with self.subTest(version=version, eol=eol), TemporaryDirectory() as tmp:
                    target = self.seed(Path(tmp).resolve(), self.releases[version], eol)
                    workflow = target.plugin / 'workflow.py'
                    edited = workflow.read_bytes() + b'# local edit' + eol
                    workflow.write_bytes(edited)
                    for command in ('doctor', 'install'):
                        output = self.invoke(command, target, 1)
                        self.assertIn('CONFLICT', output)
                        self.assertIn('workflow.py', output)
                    self.assertEqual(workflow.read_bytes(), edited)
                    self.assertFalse((target.plugin / PLUGIN_RECEIPT).exists())
