"""Multica transport recovery must not repeat an unknown write."""

import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from evolis.connectors.github import github_delivery as github
from evolis.gateway.multica import Endpoint


class MulticaRetryTests(unittest.TestCase):
    def test_read_recovers_from_eof_with_two_delays(self):
        command = ['multica', 'issue', 'comment']
        eof = subprocess.CalledProcessError(1, command, stderr=b'unexpected EOF')
        with (
            patch.object(github.subprocess, 'run', side_effect=[eof, eof, SimpleNamespace(stdout=b'[]')]) as run,
            patch.object(github.time, 'sleep') as sleep,
        ):
            self.assertEqual(github._comments(command, Path.cwd(), {'issue_id': 'test-issue'}), [])
        self.assertEqual(run.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.25, 0.5])

    def test_read_stops_after_three_attempts_and_does_not_leak_stderr(self):
        command = ['multica', 'issue', 'comment']
        eof = subprocess.CalledProcessError(1, command, stderr=b'unexpected EOF; untrusted diagnostic')
        with (
            patch.object(github.subprocess, 'run', side_effect=eof) as run,
            patch.object(github.time, 'sleep'),
            self.assertRaises(github.TransientNetworkError) as raised,
        ):
            github._comments(command, Path.cwd(), {'issue_id': 'test-issue'})
        self.assertEqual(run.call_count, 3)
        self.assertNotIn('untrusted diagnostic', str(raised.exception))

    def test_unknown_write_is_not_replayed(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        command = [Endpoint('multica', Path(tmp.name)), '--workspace-id', 'fixture', 'issue', 'comment']
        eof = subprocess.CalledProcessError(1, command, stderr=b'unexpected EOF')
        with (
            patch.object(github.subprocess, 'run', side_effect=eof) as run,
            self.assertRaises(github.TransientNetworkError),
        ):
            github._multica_cli(command, [*command, 'add', 'fixture'], 'write', Path.cwd(), data='handoff')
        run.assert_called_once()
