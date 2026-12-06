from hashlib import sha256
from importlib.metadata import version
from tempfile import TemporaryDirectory
from unittest import TestCase

from evolis.core.assets.github_resolver import AssetObject, GitHubAssetRef, ResolvedAsset
from evolis.core.assets.guide_fingerprints import load_packaged_task_guide
from evolis.core.assets.trajectory_fingerprints import AssetIdentity, git_asset_identities, write_asset_header
from evolis.core.trajectory.v1_store import SQLiteTrajectoryStore
from evolis.ports.trajectory import RUN_HEADER_SCHEMA, RunHeader


class AssetFingerprintTests(TestCase):
    def test_packaged_guide_identity(self):
        guide = load_packaged_task_guide('bundled-development-prepare')
        expected = version('hermes-evolis')
        self.assertEqual(guide.reference, f'package:hermes-evolis@{expected}:tasks/bundled-development-prepare.yaml')
        self.assertEqual(guide.fingerprint, f'{expected}+sha256:{sha256(guide.data).hexdigest()}')
        self.assertIn(b'guide:', guide.data)
        with self.assertRaises(ValueError):
            load_packaged_task_guide('../../outside')
        with self.assertRaises(FileNotFoundError):
            load_packaged_task_guide('not-a-packaged-task')

    def test_sqlite_header_roundtrip_and_conflict(self):
        sha = 'd' * 40
        header = RunHeader.model_validate({
            'schema': RUN_HEADER_SCHEMA, 'run_id': 'asset-run', 'repository': 'example/repo', 'sha': sha,
            'experiment_vector': {
                'asset_refs': {}, 'fingerprints': {}, 'runtime': 'hermes', 'tier': 3, 'baseline': {'primary': sha},
            },
            'work_snapshot': {'repositories': {'primary': {'head_sha': sha}}},
        })
        guide = load_packaged_task_guide('bundled-development-prepare')
        ref = GitHubAssetRef('example/asset', 'a' * 40, 'skills/sample')
        pin = GitHubAssetRef('example/upstream', 'b' * 40, 'skills/original')
        descriptor = AssetObject(ref, 'tree', 'c' * 40, {})
        upstream = AssetObject(pin, 'tree', 'e' * 40, {})
        assets = {'guide': AssetIdentity(guide.reference, guide.fingerprint),
                  **git_asset_identities('skill', ResolvedAsset(ref, descriptor, upstream))}
        with TemporaryDirectory() as temp:
            store = SQLiteTrajectoryStore.for_profile(temp)
            recorded = write_asset_header(store, header, assets)
            self.assertEqual(store.read_header('asset-run'), recorded)
            self.assertEqual(recorded.experiment_vector.asset_refs, {
                'guide': guide.reference, 'skill': str(ref), 'skill.upstream': str(pin),
            })
            self.assertEqual(recorded.experiment_vector.fingerprints, {
                'guide': guide.fingerprint, 'skill': f'git-tree:{descriptor.object_sha}',
                'skill.upstream': f'git-tree:{upstream.object_sha}',
            })
            self.assertEqual(header.experiment_vector.asset_refs, {})
            self.assertEqual(write_asset_header(store, header, assets), recorded)
            with self.assertRaisesRegex(ValueError, 'conflicts'):
                write_asset_header(store, recorded, {'guide': AssetIdentity(guide.reference, 'wrong')})
            self.assertEqual(store.read_header('asset-run'), recorded)
