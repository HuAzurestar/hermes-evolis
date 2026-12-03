import subprocess
import unittest
from unittest.mock import Mock, patch

from evolis import release_promotion as promotion
from evolis.workspace import WorkspaceError


class PromotionDiagnosticsTests(unittest.TestCase):
    def test_debug_reports_last_test_even_without_suite_summary(self):
        error = subprocess.CalledProcessError(
            1, promotion.DEBUG_TEST_COMMAND, output=b'private-output',
            stderr=b'test_first (test_probe.Probe.test_first) ... ok\n'
                   b'test_last (test_probe.Probe.test_last) ... ')
        with patch.object(promotion, '_git'), self.assertLogs(promotion.__name__, 'INFO') as log, \
                patch.object(promotion.subprocess, 'run', side_effect=error) as run:
            with self.assertRaises(WorkspaceError) as caught:
                promotion.test_candidate('.', 'fixture', debug=True)
        self.assertEqual(run.call_args.args[0], promotion.DEBUG_TEST_COMMAND)
        self.assertIn('exit 1', str(caught.exception))
        self.assertIn('Last test reported: test_probe.Probe.test_last.', log.output[-1])
        self.assertNotIn('private-output', '\n'.join(log.output))

    def test_failure_summary_is_bounded_and_omits_raw_details(self):
        lines = [f'FAIL: test_{i} (test_probe.Probe.test_{i})' for i in range(7)]
        error = subprocess.CalledProcessError(1, ['uv'], stderr='\n'.join(lines + ['secret=fixture']).encode())
        text = promotion._test_failure_summary(error)
        self.assertIn('test_probe.Probe.test_4', text)
        self.assertNotIn('test_probe.Probe.test_5', text)
        self.assertNotIn('secret=fixture', text)

    def test_non_case_failures_keep_only_safe_identifiers_or_categories(self):
        for stderr, expected in (
            (b'ERROR: test_sample (unittest.loader._FailedTest)\n', 'import test_sample'),
            (b'ERROR: setUpClass (test_sample.Sample)\n', 'setUpClass test_sample.Sample'),
            (b'error: Failed to build https://example.invalid/?token=fixture', 'dependency preparation'),
        ):
            with self.subTest(expected=expected):
                error = subprocess.CalledProcessError(1, ['uv'], stderr=stderr)
                summary = promotion._test_failure_summary(error)
                self.assertIn(expected, summary)
                self.assertNotIn('token=fixture', summary)

    def test_verify_debug_cannot_be_combined_with_publication(self):
        authorize = Mock(side_effect=AssertionError('unexpected authorization'))
        with patch.object(promotion, '_origin', return_value=promotion.EVOLIS_REPO), \
                patch.object(promotion, 'prior', return_value={}), \
                patch.object(promotion, '_revisions', return_value=[]), \
                patch.object(promotion, 'validate_head', return_value=('head', 'tree')), \
                patch.object(promotion, 'test_candidate') as run:
            for args in ({'debug': 1}, {'debug': True, 'publish': True}):
                with self.assertRaisesRegex(WorkspaceError, 'Use empty args or debug=true'):
                    promotion.execute(None, {}, '.', promotion.VERIFY, args, authorize)
            run.assert_not_called()
            result = promotion.execute(None, {}, '.', promotion.VERIFY, {'debug': True}, authorize)
        run.assert_called_once_with('.', 'head', debug=True)
        self.assertFalse(result['ready'])
        self.assertEqual(result['test_command'], list(promotion.DEBUG_TEST_COMMAND))
        authorize.assert_not_called()
