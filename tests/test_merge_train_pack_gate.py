"""Run the real pack gate against a tiny offline installable package."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from evolis.ports import Worktree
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
import unittest
import evolis.surfaces.cli.cli as installed

class PackFixture(unittest.TestCase):
    def test_installed_and_clean_environment(self):
        self.assertIn('site-packages', installed.__file__)
        self.assertNotIn('EVOLIS_TEST_PRIVATE_TRAIN_MARKER', os.environ)
        self.assertTrue(%s)
'''


class PackGateTest(unittest.TestCase):
    def test_real_isolated_install_and_test_verdicts_are_bound_to_candidate(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'fixture'
            source.mkdir()
            (source / 'tests').mkdir()
            (source / 'backend.py').write_text(_BACKEND, encoding='utf-8')
            (source / 'pyproject.toml').write_text(
                '[build-system]\nrequires=[]\nbuild-backend="backend"\nbackend-path=["."]\n', encoding='utf-8',
            )
            vcs = Mock()
            for passed, sha in ((True, 'b' * 40), (False, 'c' * 40)):
                (source / 'tests' / 'test_gate.py').write_text(_TEST % passed, encoding='utf-8')
                tree = Worktree(source, sha)
                vcs.create_worktree.return_value = tree
                gate = LocalPackGate(vcs, root)
                evidence: dict[str, object] = {}
                with patch.dict('os.environ', {'EVOLIS_TEST_PRIVATE_TRAIN_MARKER': 'must-not-leak'}):
                    observed = verify(gate, 'fixture', 'pre_merge', Candidate('develop', 'a' * 40, sha),
                                      evidence=evidence)
                assert observed is passed
                report = json.loads((root / str(evidence['report'])).read_text(encoding='utf-8'))
                assert report['head_sha'] == sha
                assert [step['exit_code'] for step in report['steps']] == [0, 0, 0, 0 if passed else 1]
                assert not (source / 'tests' / '__pycache__').exists()
                vcs.remove_worktree.assert_called_with(tree, repo_key='primary')
