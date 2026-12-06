import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import evolis.cli as cli
import evolis.continuation as continuation
import evolis.github_delivery as github_delivery
import evolis.multica_integration as multica_integration
import evolis.release_promotion as release_promotion
import evolis.updates as updates
import evolis.workspace as workspace
from evolis.child_env import generic_child_env


KEY = 'EVOLIS_SECRET_MASTER_KEY'
CANARY = 'synthetic-master-key'
KEEP = 'EVOLIS_TEST_CHILD_SETTING'
PROBE = [sys.executable, '-I', '-c',
         'import json, os; print(json.dumps([any(k.upper() == "EVOLIS_SECRET_MASTER_KEY" '
         'for k in os.environ), os.environ.get("EVOLIS_TEST_CHILD_SETTING")]))']


class ChildEnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.system_env = {'SystemRoot': os.environ['SystemRoot']} if os.name == 'nt' else {}
        env = patch.dict(os.environ, {**self.system_env, KEY: CANARY, KEEP: 'retained'}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_explicit_environment_is_filtered_case_insensitively_without_mutation(self):
        source = {KEY.lower(): CANARY, KEEP: 'explicit', KEY + '_OTHER': 'unrelated'}
        self.assertEqual(generic_child_env(source), {KEEP: 'explicit', KEY + '_OTHER': 'unrelated'})
        self.assertEqual(source[KEY.lower()], CANARY)
        self.assertEqual(generic_child_env({}), {})
        self.assertEqual(os.environ[KEY], CANARY)

    def test_json_children_filter_inherited_and_explicit_environments(self):
        for source in (None, {**self.system_env, KEY.lower(): CANARY, KEEP: 'retained'}):
            with self.subTest(inherited=source is None):
                self.assertEqual(github_delivery._cli(PROBE, 'fixture', None, child_env=source), [False, 'retained'])
                self.assertEqual(multica_integration._read_json(PROBE, source), [False, 'retained'])
        self.assertEqual(os.environ[KEY], CANARY)

    def test_git_helpers_keep_their_existing_environment_rules(self):
        with patch.dict(os.environ, GIT_CONFIG_COUNT='9', EVOLIS_GITHUB_TOKEN_TEST='fixture-token'), \
             patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0, stdout='ok')) as run:
            workspace._git('.', 'status', local_only=True)
            updates._git('status')
        workspace_env, update_env = [call.kwargs['env'] for call in run.call_args_list]
        for env in (workspace_env, update_env):
            self.assertNotIn(KEY, env)
            self.assertEqual(env[KEEP], 'retained')
            self.assertEqual(env['GIT_TERMINAL_PROMPT'], '0')
        self.assertNotIn('GIT_CONFIG_COUNT', workspace_env)
        self.assertNotIn('EVOLIS_GITHUB_TOKEN_TEST', workspace_env)
        self.assertEqual(workspace_env['GIT_ALLOW_PROTOCOL'], '')
        self.assertEqual(update_env['GCM_INTERACTIVE'], 'Never')

    def test_multica_cannot_forward_master_key_as_its_token(self):
        connection = {'auth': {'type': 'env', 'env_var': KEY}, 'server_url': 'https://example.invalid'}
        cfg = {'connections': {'fixture': connection}}
        with self.assertRaisesRegex(workspace.WorkspaceError, 'credential environment variable is unavailable'):
            multica_integration._command(connection, cfg, cli='multica')
        connection['auth']['env_var'] = 'FIXTURE_MULTICA_TOKEN'
        with patch.dict(os.environ, FIXTURE_MULTICA_TOKEN='fixture-token'):
            _, env = multica_integration._command(connection, cfg, cli='multica')
        self.assertNotIn(KEY, env)
        self.assertNotIn('FIXTURE_MULTICA_TOKEN', env)
        self.assertEqual(env['MULTICA_TOKEN'], 'fixture-token')

    def test_continuation_git_probes_do_not_inherit_the_key(self):
        with patch('subprocess.check_output', side_effect=[b'head', b'']) as run:
            self.assertIsNotNone(continuation._worktree_fingerprint({'worktree': '.'}))
        self.assertEqual(run.call_count, 2)
        for call in run.call_args_list:
            self.assertNotIn(KEY, call.kwargs['env'])
            self.assertEqual(call.kwargs['env'][KEEP], 'retained')

    def test_hermes_config_probe_excludes_key_but_plugin_host_retains_it(self):
        responses = [subprocess.CompletedProcess([], 0, stdout='"fixture-model"'),
                     subprocess.CompletedProcess([], 0)]
        with patch('subprocess.run', side_effect=responses) as run:
            self.assertEqual(cli.launch_tui(['hermes'], 'evolis', {}, Path('fixture.env')), 0)
        probe, tui = run.call_args_list
        self.assertNotIn(KEY, probe.kwargs['env'])
        self.assertEqual(tui.kwargs['env'][KEY], CANARY)
        self.assertEqual(probe.kwargs['env'][KEEP], 'retained')
        handoff = str(Path('fixture.env').resolve())
        self.assertEqual(tui.kwargs['env']['_EVOLIS_INTERNAL_LAUNCHER_ENV_FILE'], handoff)
        self.assertEqual(tui.kwargs['env']['EVOLIS_LAUNCHER_ENV_FILE'], handoff)
        self.assertNotIn('_EVOLIS_INTERNAL_LAUNCHER_ENV_FILE', os.environ)

    def test_candidate_test_subprocess_has_no_master_key(self):
        with patch.object(release_promotion, '_git'), patch('subprocess.run') as run:
            release_promotion.test_candidate(Path.cwd(), 'a' * 40)
        run.assert_called_once()
        self.assertNotIn(KEY, run.call_args.kwargs['env'])
        self.assertEqual(run.call_args.kwargs['env'][KEEP], 'retained')