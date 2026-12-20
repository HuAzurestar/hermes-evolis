"""Characterize the existing comparison boundaries before naming their limits."""

import unittest
from email.message import Message
from http import HTTPStatus
from pathlib import Path
from unittest.mock import Mock

from pydantic import ValidationError

from evolis.connectors.multica import multica_integration as multica
from evolis.contracts.dashboard import QueuedDelegation
from evolis.core.trajectory.trajectory_stats import BILLABLE, Pricing
from evolis.surfaces.dashboard.dashboard_updates import install_request


class ComparisonBoundaryTests(unittest.TestCase):
    def test_multica_text_and_cli_paths_allow_spaces_but_not_controls(self):
        for char in ('\x1f', ' ', '!', '~', '\x7f', 'é'):
            with self.subTest(char=repr(char)):
                text = f'agent{char}name'
                path = str(Path.cwd() / text)
                if char in ('\x1f', '\x7f'):
                    self.assertFalse(multica._text(text))
                    with self.assertRaises(multica.WorkspaceError):
                        multica._cli_path(path)
                else:
                    self.assertTrue(multica._text(text))
                    self.assertEqual(multica._cli_path(path), path)

    def test_multica_origin_rejects_stripped_controls_and_spaces(self):
        origin = 'https://example.org/multica'
        self.assertEqual(multica._url(origin).geturl(), origin)
        for char in ('\x1f', ' ', '\t', '\x7f', 'é'):
            with self.subTest(char=repr(char)), self.assertRaises(multica.WorkspaceError):
                multica._url(char + origin)

    def test_queued_issue_url_control_boundaries(self):
        def parse(suffix):
            return QueuedDelegation.model_validate({
                'target': 'reviewer', 'issue_url': f'https://example.org/issues/x{suffix}',
                'wait_duration_ms': 1, 'retry_count': 0,
            })

        for char in ('\x1f', ' ', '\x7f'):
            with self.subTest(char=repr(char)), self.assertRaises(ValidationError):
                parse(char)
        for char in ('!', '~', 'é'):
            with self.subTest(char=repr(char)):
                self.assertEqual(parse(char).issue_url, f'https://example.org/issues/x{char}')

    def test_price_keys_are_provider_model_pairs(self):
        rates = dict.fromkeys(BILLABLE, 1)
        pair = ('provider', 'model')
        self.assertIn(pair, Pricing({pair: rates}).rates)
        for key in (pair[:1], (*pair, 'extra'), ('provider', '')):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'provider, model'):
                Pricing({key: rates})

    def test_install_form_byte_limit_precedes_dispatch(self):
        headers = Message()
        headers['Origin'] = 'https://example.org'
        headers['Content-Type'] = 'application/x-www-form-urlencoded'
        service = Mock(spec=['start_install'])
        service.start_install.return_value = HTTPStatus.ACCEPTED
        data = b'channel=stable&tag=v&commit=c&token=x'.ljust(1024, b'x')

        def submit(body):
            return install_request(service, headers=headers, origin=headers['Origin'], query='', data=body)

        self.assertEqual(submit(data + b'x'), HTTPStatus.BAD_REQUEST)
        service.start_install.assert_not_called()
        self.assertEqual(submit(data), HTTPStatus.ACCEPTED)
        service.start_install.assert_called_once_with(
            channel='stable', tag='v', commit='c', token=data.split(b'=')[-1].decode(),
        )
