"""Process environment helpers preserve legacy precedence and child isolation."""

import os
import unittest
from unittest.mock import patch

from evolis.adapters.hermes.child_env import generic_child_env as legacy_child_env
from evolis.core.config import environment, git_child_env


class ProcessEnvironmentTests(unittest.TestCase):
    def test_explicit_internal_launcher_handoff_precedes_legacy_alias(self):
        with patch.dict(os.environ, {environment.LAUNCHER_ENV_FILE: '/legacy/.env'}, clear=True):
            self.assertEqual(environment.launcher_env_file(), '/legacy/.env')
            os.environ[environment.INTERNAL_LAUNCHER_ENV_FILE] = '/internal/.env'
            self.assertEqual(environment.launcher_env_file(), '/internal/.env')

    def test_wake_host_identity_prefers_internal_even_when_empty(self):
        from evolis._plugin.host_signals import wake_host_id
        with patch.dict(os.environ, {'EVOLIS_WAKE_HOST_ID': 'legacy'}, clear=True):
            self.assertEqual(wake_host_id(), 'legacy')
            os.environ[environment.INTERNAL_WAKE_HOST_ID] = 'new'
            self.assertEqual(wake_host_id(), 'new')
            os.environ[environment.INTERNAL_WAKE_HOST_ID] = ''
            self.assertEqual(wake_host_id(), '')

    def test_live_lookup_distinguishes_missing_and_explicit_empty(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(environment.environment_value('HERMES_PYTHON'))
            self.assertEqual(environment.environment_value('HERMES_PYTHON', 'dotenv'), 'dotenv')
            with self.assertRaises(KeyError):
                environment.require_environment_value('HERMES_PYTHON')
            os.environ['HERMES_PYTHON'] = ''
            self.assertEqual(environment.environment_value('HERMES_PYTHON', 'dotenv'), '')
            self.assertEqual(environment.require_environment_value('HERMES_PYTHON'), '')

    def test_unfiltered_launcher_copy_and_filtered_child_copies_are_independent(self):
        values = {
            'evolis_secret_master_key': 'vault-key',
            'evolis_github_token_project': 'project-token',
            'git_config_count': '2',
            'LANG': '',
        }
        with patch.dict(os.environ, values, clear=True):
            launcher = environment.process_environment()
            self.assertIn(environment.MASTER_KEY_ENV, {key.upper() for key in launcher})
            launcher[environment.LAUNCHER_ENV_FILE] = '/launcher/.env'
            self.assertNotIn(environment.LAUNCHER_ENV_FILE, os.environ)
            self.assertNotIn(environment.MASTER_KEY_ENV, {key.upper() for key in legacy_child_env(launcher)})
            self.assertEqual(legacy_child_env({}), {})
            self.assertEqual(git_child_env(), {'LANG': ''})
            self.assertEqual(environment.selected_environment(('LANG', 'LC_ALL')), {'LANG': ''})

    def test_override_checks_names_case_insensitively_even_with_empty_values(self):
        with patch.dict(os.environ, {'git_directory': ''}, clear=True):
            options = {'prefixes': ('GIT_CONFIG',), 'names': {'GIT_DIR'}}
            self.assertFalse(environment.has_environment_override(**options))
            os.environ['git_config_count'] = ''
            self.assertTrue(environment.has_environment_override(**options))
            del os.environ['git_config_count']
            os.environ['git_dir'] = ''
            self.assertTrue(environment.has_environment_override(**options))
