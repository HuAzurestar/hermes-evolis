import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase


class InstalledConfigCommandTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(tmp.name)
        dotenv = root / '.env'
        sentinel = 'synthetic-credential-not-for-output'
        dotenv.write_text(f'EVOLIS_ALLOW_LOCAL_CLI_WAKE=1\nMULTICA_TOKEN={sentinel}\n', encoding='utf-8')
        env = {key: os.environ[key] for key in ('PATH', 'SYSTEMROOT', 'LANG', 'LC_ALL') if key in os.environ}
        env.update(TMPDIR=str(root), HOME=str(root), USERPROFILE=str(root), MULTICA_TOKEN=sentinel)
        base = [sys.executable, '-I', '-c', 'from evolis.cli import main; raise SystemExit(main())', 'config']

        def invoke(action, *options, **kwargs):
            return subprocess.run(
                [*base, action, *options, '--profile-root', str(root)], cwd=root, env={**env, **kwargs},
                capture_output=True, text=True, check=False, timeout=15,
            )

        legacy = root / 'evolis/projects.json'
        workflow = root / 'evolis/workflow-configs/math-paper.json'
        workflow.parent.mkdir(parents=True)
        legacy.write_text('{"projects":{}}', encoding='utf-8')
        workflow.write_text(json.dumps({'schema': 'evolis.workflow-config/v1', 'tex_entry': 'private.tex'}),
                            encoding='utf-8')
        self.invoke = invoke
        self.workflow = workflow
        self.legacy = legacy
        self.sentinel = sentinel

    def test_migrate_then_show_keeps_legacy_token_private(self):
        invoke, root, sentinel = self.invoke, self.root, self.sentinel
        dotenv = root / '.env'
        before = invoke('show')
        self.assertEqual(before.returncode, 0, before.stderr)
        self.assertEqual(json.loads(before.stdout)['legacy_json'],
                         ['evolis/projects.json', 'evolis/workflow-configs/math-paper.json'])
        self.assertTrue(json.loads(before.stdout)['warnings'])
        preview = invoke('migrate', '--dry-run', EVOLIS_ALLOW_LOCAL_CLI_WAKE='0')
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertFalse((root / 'evolis.yaml').exists())
        planned = json.loads(preview.stdout)
        self.assertTrue(planned['dry_run'])
        self.assertEqual(planned['migrated'], {})
        self.assertEqual(set(planned['planned']),
                         {'allow_local_cli_wake', 'projects', 'workflow_configs.math-paper'})
        migrate = invoke('migrate')
        self.assertEqual(migrate.returncode, 0, migrate.stderr)
        applied = json.loads(migrate.stdout)
        self.assertEqual(applied['credentials'], 'unchanged')
        self.assertFalse(applied['dry_run'])
        self.assertEqual(applied['migrated'], planned['planned'])
        self.assertEqual(applied['action'], 'create')
        self.assertTrue(self.workflow.exists() and self.legacy.exists())
        self.assertIn(sentinel, dotenv.read_text(encoding='utf-8'))
        self.assertNotIn(sentinel, (root / 'evolis.yaml').read_text(encoding='utf-8'))
        show = invoke('show')
        self.assertEqual(show.returncode, 0, show.stderr)
        self.assertNotIn(sentinel, show.stdout + show.stderr)
        for result in (before, preview, migrate, show):
            self.assertNotIn('private.tex', result.stdout + result.stderr)
            self.assertNotIn(sentinel, result.stdout + result.stderr)
        data = json.loads(show.stdout)
        self.assertEqual(data['legacy_json'], [])
        self.assertEqual(data['warnings'], [])
        self.assertEqual(data['policy_sources'], {'projects': 'evolis.yaml',
                                                  'workflow_configs.math-paper': 'evolis.yaml'})
        self.assertEqual(data['secrets']['MULTICA_TOKEN'], {'present': True})
        yaml_value = data['settings']['allow_local_cli_wake']
        self.assertIs(yaml_value['value'], True)
        overridden = invoke('show', EVOLIS_ALLOW_LOCAL_CLI_WAKE='0')
        self.assertEqual(overridden.returncode, 0, overridden.stderr)
        effective = json.loads(overridden.stdout)['settings']['allow_local_cli_wake']
        self.assertIs(effective['value'], False)
        self.assertNotEqual(effective['source'], yaml_value['source'])

    def test_removing_yaml_restores_the_original_readers(self):
        before = self.invoke('show')
        result = self.invoke('migrate')
        self.assertEqual(result.returncode, 0, result.stderr)
        (self.root / 'evolis.yaml').unlink()
        fallback = self.invoke('show')
        self.assertEqual(fallback.returncode, 0, fallback.stderr)
        self.assertEqual(json.loads(fallback.stdout), json.loads(before.stdout))

    def test_bad_override_is_redacted_in_both_commands(self):
        invoke, sentinel = self.invoke, self.sentinel
        row = {'schema': 'evolis.workflow-config/v1', 'token': sentinel}
        self.workflow.write_text(json.dumps(row), encoding='utf-8')
        for failure in (invoke('show'), invoke('migrate', '--dry-run'), invoke('migrate')):
            self.assertEqual(failure.returncode, 1)
            self.assertEqual(failure.stdout, '')
            self.assertNotIn(sentinel, failure.stderr)
            self.assertNotIn('Traceback', failure.stderr)
        self.assertFalse((self.root / 'evolis.yaml').exists())
