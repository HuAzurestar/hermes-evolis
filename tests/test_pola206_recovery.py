"""Fault injection at the read-only CLI and promotion entry boundaries."""

from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, call, patch

from evolis.connectors.multica import multica_integration
from evolis.core.session_binding import Caller, SessionBinding
from evolis.core.workflow import CapabilityRegistry
from evolis.workflows.release_promote import release_promotion


class ReadRecoveryTests(unittest.TestCase):
    def test_multica_retries_eof_and_tls_only_with_transport_evidence(self):
        command = ['multica', 'workspace', 'list', '--output', 'json']
        eof = subprocess.CalledProcessError(1, command, stderr=b'read: EOF fixture-private-diagnostic')
        tls = subprocess.CalledProcessError(1, command, stderr=b'TLS handshake timeout')
        auth = subprocess.CalledProcessError(1, command, stderr=b'HTTP 403 forbidden; read: EOF')
        okay = subprocess.CompletedProcess(command, 0, b'{"workspaces": []}', b'')
        for effects, expected in (([eof, tls, okay], None), ([eof, tls, eof], 'transient_network_error'),
                                  ([auth], 'cli_exit')):
            with (self.subTest(expected=expected),
                  patch.object(multica_integration.subprocess, 'run', side_effect=effects) as run,
                  patch.object(multica_integration.time, 'sleep') as sleep):
                if expected:
                    with self.assertRaises(multica_integration.MulticaReadFailure) as failure:
                        multica_integration._read_json(command)
                    self.assertEqual(failure.exception.facts, {'kind': expected, 'exit_code': 1})
                    self.assertNotIn('fixture-private-diagnostic', str(failure.exception))
                else:
                    self.assertEqual(multica_integration._read_json(command), {'workspaces': []})
                self.assertEqual(run.call_args_list, [run.call_args] * len(effects))
                self.assertEqual(sleep.call_args_list, [call(0.25), call(0.5)][:len(effects) - 1])


class PromotionEntryTests(unittest.TestCase):
    def test_requires_issue_before_creating_new_promotion(self):
        with TemporaryDirectory() as directory:
            session = SessionBinding(Path(directory))
            with self.assertRaisesRegex(ValueError, 'Multica source issue'):
                session.run(Caller('local', 'agent:fixture:local:dm:chat'),
                            {'workflow_name': release_promotion.WORKFLOW}, CapabilityRegistry({}, {}))
            self.assertEqual(list(session.store.list_runs()), [])

    def test_existing_review_required_run_without_issue_cannot_prepare(self):
        snapshot = {'task_states': {'prepare-promote': 'R', 'review': 'C'}}
        authorize = Mock()
        promotion = release_promotion
        with (patch.object(promotion, '_origin', return_value=promotion.EVOLIS_REPO),
              patch.object(promotion, 'prepare') as prepare,
              self.assertRaisesRegex(ValueError, 'verified Multica source issue')):
            promotion.execute(None, snapshot, None, promotion.PREPARE,
                              {'source_branch': 'release-20261206081127-295', 'target': 'develop'}, authorize)
        authorize.assert_not_called()
        prepare.assert_not_called()
