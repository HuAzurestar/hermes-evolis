import base64
import json
import os
import sqlite3
import subprocess
import sysconfig
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from evolis.core.assets.benchmark_export import CANDIDATE_SCHEMA
from evolis.core.secrets import env_secrets
from evolis.core.trajectory.v1_store import SQLiteTrajectoryStore
from evolis.ports.trajectory import EVENT_SCHEMA, RUN_HEADER_SCHEMA, RunHeader, TrajectoryEvent

_RUN = 'a1' * 16
_OTHER = 'b2' * 16
_PROFILE_SECRET = 'fixture-only.vault opaque+π'
_RUN_SECRET = 'fixture-value:custom.vault@opaque'
_PROJECT_SECRET = 'fixture-only_project.literal!'
_TOKEN = 'ghp_' + 'Xy' * 12
_PATH = r'C:\Users\PrivatePerson\private.env'
_MASTER = base64.urlsafe_b64encode(b'fixture key material'.ljust(32, b'!')).decode('ascii')


class InstalledBenchmarkExportTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.root = self.home / 'profile'
        self.store = SQLiteTrajectoryStore.for_profile(self.root)
        filename = 'evolis.exe' if os.name == 'nt' else 'evolis'
        self.cli = Path(sysconfig.get_path('scripts')) / filename
        if not self.cli.is_file():
            self.skipTest('Install the package to exercise the console script.')
        self.env = {key: os.environ[key] for key in ('PATH', 'SYSTEMROOT') if key in os.environ}
        self.env.update(HOME=str(self.home), HERMES_HOME=str(self.root), EVOLIS_SECRET_MASTER_KEY=_MASTER)

    def _header(self, fingerprints, run_id=_RUN):
        sha = 'f' * 40
        header = RunHeader.model_validate({
            'schema': RUN_HEADER_SCHEMA, 'run_id': run_id, 'repository': 'omitted/repository', 'sha': sha,
            'experiment_vector': {
                'asset_refs': {'workflow': 'omitted-asset-reference'}, 'fingerprints': fingerprints,
                'runtime': 'omitted-runtime', 'tier': 1, 'baseline': {'primary': sha},
            },
            'work_snapshot': {'repositories': {'primary': {'head_sha': sha}}},
        })
        self.store.write_header(header, requirement_snapshot=b'omitted-unread-snapshot')

    def _event(self, kind, seconds, run_id=_RUN, **extra):
        self.store.append_event(TrajectoryEvent.model_validate_json(json.dumps({
            'schema': EVENT_SCHEMA, 'run_id': run_id, 'event_type': kind,
            'ts': f'2026-12-06T00:00:{seconds:02}Z', 'account_label': 'omitted-account', **extra,
        })), payload=b'omitted-unread-payload')

    def _secrets(self, slots):
        # Use real authenticated ciphertext; only key provisioning is isolated
        # from the machine's native credential manager in the fixture process.
        with patch.dict('os.environ', self.env, clear=True), patch.object(env_secrets, '_native_backend', return_value=None):
            for scope, subject, value in slots:
                env_secrets.set_scoped_secret(
                    self.root, scope=scope, subject=subject, name='FIXTURE_TOKEN', value=value,
                )

    def _invoke(self, *args, **env_overrides):
        return subprocess.run(
            [str(self.cli), 'trajectory', 'export-benchmark',
             '--profile-root', str(self.root), '--run-id', _RUN, *args],
            cwd=self.home, env={**self.env, **env_overrides}, capture_output=True, text=True, timeout=20, check=False,
        )

    def _assert_closed(self, result):
        self.assertEqual((result.returncode, result.stdout), (1, ''))
        self.assertEqual(result.stderr, 'evolis trajectory export-benchmark: candidate unavailable; no data exported\n')

    def test_real_vault_and_regex_redact_candidate_keys_and_values(self):
        self._header({'workflow': 'stable-fingerprint', 'profile': _PROFILE_SECRET.replace(' ', '')})
        # Contract identifiers cannot contain whitespace; store the actual
        # simulated exact value with the same shape as recorded observations.
        profile_value = _PROFILE_SECRET.replace(' ', '')
        self._secrets([('profile', None, profile_value), ('run', _RUN, _RUN_SECRET),
                       ('project', 'demo', _PROJECT_SECRET), ('run', _OTHER, 'unrelated-value')])
        self._event(f'kind.{_RUN_SECRET}', 2)
        self._event(_TOKEN, 1)
        self._event(_PATH, 3)
        self._event(f'prefix{_PROJECT_SECRET}suffix', 4)
        self._event('friction_detected', 5, duration_ms=5, error_class='timeout', friction_code='F7')
        self._header({'other': 'other-run-only'}, _OTHER)
        self._event('not-selected', 0, _OTHER)
        # Removing the blob directory must not affect an envelope-only export.
        for blob in (self.root / 'evolis' / 'blobs').glob('*/*'):
            blob.unlink()
        result = self._invoke('--project', 'demo')
        self.assertEqual((result.returncode, result.stderr), (0, ''))
        self.assertEqual(result.stdout, self._invoke('--project', 'demo').stdout)
        self.assertEqual(json.loads(result.stdout), {
            'schema': CANDIDATE_SCHEMA, 'asset_fingerprints': {'workflow': 'stable-fingerprint', 'profile': ''},
            'events': [
                {'event_type': '[REDACTED]', 'offset_ms': 0},
                {'event_type': 'kind.', 'offset_ms': 1000},
                {'event_type': '[REDACTED]', 'offset_ms': 2000},
                {'event_type': 'prefixsuffix', 'offset_ms': 3000},
                {'event_type': 'friction_detected', 'offset_ms': 4000, 'duration_ms': 5,
                 'error_class': 'timeout', 'friction_code': 'F7'},
            ],
        })
        for omitted in (profile_value, _RUN_SECRET, _PROJECT_SECRET, _TOKEN, 'PrivatePerson', _RUN, 'omitted-', '2026-'):
            self.assertNotIn(omitted, result.stdout)

    def test_bad_vault_key_never_falls_back_to_regex_only(self):
        self._header({'workflow': _RUN_SECRET})
        self._event('observed', 0)
        self._secrets([('run', _RUN, _RUN_SECRET)])
        self._assert_closed(self._invoke(EVOLIS_SECRET_MASTER_KEY=''))

    def test_exact_and_pattern_key_collisions_fail_closed(self):
        for fingerprints, with_vault in (({'same': 'a', 'same' + _RUN_SECRET: 'b'}, True),
                                         ({_TOKEN: 'a', _PATH: 'b'}, False)):
            with self.subTest(with_vault=with_vault):
                root = self.root / str(with_vault)
                self.root, self.store = root, SQLiteTrajectoryStore.for_profile(root)
                self._header(fingerprints)
                self._event('observed', 0)
                if with_vault:
                    self._secrets([('run', _RUN, _RUN_SECRET)])
                self._assert_closed(self._invoke())

    def test_regex_still_runs_without_vault(self):
        self._header({f'/home/private/{_TOKEN}': 'relative/.ssh/private-key'})
        self._event('observed', 0)
        result = self._invoke()
        self.assertEqual((result.returncode, result.stderr), (0, ''))
        self.assertEqual(json.loads(result.stdout)['asset_fingerprints'], {'[REDACTED]': '[REDACTED]'})
        self.assertFalse((self.root / 'evolis' / 'secrets.enc.json').exists())

    def test_missing_and_malformed_trajectory_fail_closed(self):
        self._assert_closed(self._invoke())
        self.assertFalse((self.root / 'evolis' / 'storage.sqlite3').exists())
        self._header({})
        self._assert_closed(self._invoke())
        self._event('observed', 0)
        with closing(sqlite3.connect(self.root / 'evolis' / 'storage.sqlite3')) as conn, conn:
            conn.execute('INSERT INTO trajectory_events(run_id, event_json) VALUES (?, ?)',
                         (_RUN, f'not JSON {_RUN_SECRET}'))
        self._assert_closed(self._invoke())
