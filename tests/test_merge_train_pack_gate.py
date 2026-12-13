"""Run the real pack gate against a tiny offline installable package."""

import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from evolis.ports import Worktree
from evolis.workflows.merge_train import local_pack_gate
from evolis.workflows.merge_train.gates import Candidate, verify
from evolis.workflows.merge_train.local_pack_gate import LocalPackGate

__all__: list[str] = []

_BACKEND = '''
from pathlib import Path
from zipfile import ZipFile

METADATA = 'fixture_train-1.0.dist-info'

def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    name = 'fixture_train-1.0-py3-none-any.whl'
    with ZipFile(Path(wheel_directory) / name, 'w') as z:
        z.writestr(METADATA + '/METADATA', 'Metadata-Version: 2.1\\nName: fixture-train\\nVersion: 1.0\\nProvides-Extra: quality\\n')
        z.writestr(METADATA + '/WHEEL', 'Wheel-Version: 1.0\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n')
        z.writestr(METADATA + '/RECORD', '')
        z.writestr('evolis/surfaces/cli/cli.py', 'def main(): return 0\\n')
    return name
'''
_TEST = '''
import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path
import evolis.surfaces.cli.cli as installed

class PackFixture(unittest.TestCase):
    def test_installed_and_clean_environment(self):
        self.assertIn('site-packages', installed.__file__)
        self.assertNotIn('EVOLIS_TEST_PRIVATE_TRAIN_MARKER', os.environ)
        if sys.platform == 'darwin':
            with tempfile.TemporaryDirectory(prefix='ed-') as tmp:
                endpoint = Path(tmp).resolve() / 'p/evolis/daemon/rpc.sock'
                endpoint.parent.mkdir(parents=True)
                with socket.socket(socket.AF_UNIX) as listener:
                    listener.bind(str(endpoint))
        self.assertTrue(%s)
'''


class PackGateTest(unittest.TestCase):
    @unittest.skipUnless(sys.platform == 'darwin', 'Darwin socket path budget')
    def test_darwin_scratch_accounts_for_encoded_parent_length(self):
        short = Path('/Users') / ('x' * 20)
        long = Path('/Users') / ('界' * 20)
        self.assertEqual(local_pack_gate._scratch_parent(short / 'pack'), short.resolve())
        self.assertEqual(local_pack_gate._scratch_parent(long / 'pack'), Path('/private/tmp'))

    def test_real_isolated_install_and_test_verdicts_are_bound_to_candidate(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'fixture'
            source.mkdir()
            (source / 'tests').mkdir()

            (source / 'pyproject.toml').write_text(
                '[build-system]\nrequires=[]\nbuild-backend="backend"\nbackend-path=["."]\n', encoding='utf-8',
            )
            vcs = Mock()
            for passed, sha, smoke_code in ((True, 'b' * 40, 0), (False, 'c' * 40, 0), (False, 'd' * 40, 1)):
                backend = _BACKEND.replace('def main(): return 0', f'def main(): return {smoke_code}')
                (source / 'backend.py').write_text(backend, encoding='utf-8')
                (source / 'tests' / 'test_gate.py').write_text(_TEST % passed, encoding='utf-8')
                tree = Worktree(source, sha)
                vcs.create_worktree.return_value = tree
                gate = LocalPackGate(vcs, root)
                evidence: dict[str, object] = {}
                with patch.dict('os.environ', {'EVOLIS_TEST_PRIVATE_TRAIN_MARKER': 'must-not-leak'}):
                    observed = verify(gate, 'fixture', 'pre_merge', Candidate('develop', 'a' * 40, sha),
                                      evidence=evidence)
                path = root / str(evidence['report'])
                report = json.loads(path.read_text(encoding='utf-8'))
                if passed and observed is not passed:
                    log = path.parent / (report['steps'][-1]['step'] + '.log')
                    self.fail(log.read_text(encoding='utf-8')[-1200:])
                assert observed is passed
                assert report['head_sha'] == sha
                expected = [0, 0, 1] if smoke_code else [0, 0, 0, 0 if passed else 1]
                assert [step['exit_code'] for step in report['steps']] == expected
                assert not (source / 'tests' / '__pycache__').exists()
                vcs.remove_worktree.assert_called_with(tree, repo_key='primary')
