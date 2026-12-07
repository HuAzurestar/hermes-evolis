from unittest import TestCase

from evolis._plugin import SYSTEM_GUIDE


class SystemGuideBudgetTests(TestCase):
    def test_system_guide_fits_hermes_prompt_budget(self):
        self.assertTrue(SYSTEM_GUIDE.strip())
        self.assertLess(len(SYSTEM_GUIDE), 3500)
        self.assertLessEqual(len(SYSTEM_GUIDE.splitlines()), 10)
