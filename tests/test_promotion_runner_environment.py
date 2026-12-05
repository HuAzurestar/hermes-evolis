import subprocess
import unittest
from unittest.mock import patch

from evolis.workflows.release_promote import release_promotion as promotion


class PromotionRunnerEnvironmentTests(unittest.TestCase):
    def test_candidate_does_not_inherit_gateway_pythonpath(self):
        inherited = {'PYTHONPATH': 'foreign libs', 'PythonPath': 'other libs', 'PATH': 'test path'}
        for debug in (False, True):
            with (self.subTest(debug=debug), patch.object(promotion, '_git'),
                  patch.object(promotion, 'generic_child_env', return_value=inherited),
                  patch.object(subprocess, 'run') as run):
                promotion.test_candidate('.', 'a' * 40, debug=debug)
                self.assertEqual(run.call_args.args[0], promotion.DEBUG_TEST_COMMAND if debug else promotion.TEST_COMMAND)
                self.assertEqual(run.call_args.kwargs['env'], {'PATH': 'test path'})
                self.assertIs(run.call_args.kwargs['check'], True)
                self.assertEqual(inherited['PYTHONPATH'], 'foreign libs')
