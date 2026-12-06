import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase


class InstalledConfigCommandTests(TestCase):
    def test_migrate_then_show_keeps_legacy_token_private(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            dotenv = root / '.env'
            sentinel = 'synthetic-credential-not-for-output'
            dotenv.write_text(f'EVOLIS_ALLOW_LOCAL_CLI_WAKE=1\nMULTICA_TOKEN={sentinel}\n', encoding='utf-8')
            env = {key: os.environ[key] for key in ('PATH', 'SYSTEMROOT', 'LANG', 'LC_ALL') if key in os.environ}
            env.update(HOME=str(root), USERPROFILE=str(root), MULTICA_TOKEN=sentinel)
            base = [sys.executable, '-I', '-c', 'from evolis.cli import main; raise SystemExit(main())', 'config']

            def invoke(action, **kwargs):
                return subprocess.run(
                    [*base, action, '--profile-root', str(root)], cwd=root, env={**env, **kwargs},
                    capture_output=True, text=True, check=False, timeout=15,
                )

            migrate = invoke('migrate')
            self.assertEqual(migrate.returncode, 0, migrate.stderr)
            self.assertEqual(json.loads(migrate.stdout)['credentials'], 'unchanged')
            self.assertIn(sentinel, dotenv.read_text(encoding='utf-8'))
            self.assertNotIn(sentinel, (root / 'evolis.yaml').read_text(encoding='utf-8'))
            show = invoke('show')
            self.assertEqual(show.returncode, 0, show.stderr)
            self.assertNotIn(sentinel, show.stdout + show.stderr)
            data = json.loads(show.stdout)
            self.assertEqual(data['secrets']['MULTICA_TOKEN'], {'present': True})
            yaml_value = data['settings']['allow_local_cli_wake']
            self.assertIs(yaml_value['value'], True)
            overridden = invoke('show', EVOLIS_ALLOW_LOCAL_CLI_WAKE='0')
            self.assertEqual(overridden.returncode, 0, overridden.stderr)
            effective = json.loads(overridden.stdout)['settings']['allow_local_cli_wake']
            self.assertIs(effective['value'], False)
            self.assertNotEqual(effective['source'], yaml_value['source'])
