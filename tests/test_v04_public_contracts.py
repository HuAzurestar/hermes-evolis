"""Public import and common timestamp behavior of the frozen v0.4 contracts."""

import json
import unittest
from datetime import timezone

import evolis.ports as ports
from evolis.contracts import rpc, secrets
from evolis.ports import TrajectoryStore, trajectory


class PublicContractTest(unittest.TestCase):
    def test_trajectory_is_exported_from_ports(self):
        self.assertIs(TrajectoryStore, trajectory.TrajectoryStore)
        for name in trajectory.__all__:
            with self.subTest(name=name):
                self.assertIn(name, ports.__all__)
                self.assertIs(getattr(ports, name), getattr(trajectory, name))

    def test_wire_exports_exist(self):
        for module in (rpc, secrets):
            for name in module.__all__:
                with self.subTest(module=module.__name__, name=name):
                    self.assertTrue(hasattr(module, name))

    def test_audit_timestamp_normalizes_offset_to_utc(self):
        event = secrets.SecretUsed.model_validate_json(json.dumps({
            'event': 'secret_used', 'grant_id': 'g1', 'scope': 'run', 'run_id': 'a' * 32,
            'task': 'publish', 'tool': 'push', 'secret': 'GH_TOKEN',
            'used_at': '2026-12-04T14:00:00+08:00', 'use_number': 1,
        }))
        self.assertIs(event.used_at.tzinfo, timezone.utc)
        self.assertEqual(event.used_at.isoformat(), '2026-12-04T06:00:00+00:00')
