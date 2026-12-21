import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from evolis.core.config import workflow_config
from evolis.core.config.migrate import MigrationError, migrate_config, migration_report
from evolis.core.config.profile_document import load_document
from evolis.core.config.project_context import load_projects
from evolis.core.config.snapshot import load_snapshot


class ConfigMigrationTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / 'evolis').mkdir()
        self.legacy = self.root / 'evolis/projects.json'
        self.target = self.root / 'evolis.yaml'
        self.env = self.root / '.env'
        self.workflow = self.root / workflow_config.DIRECTORY / 'generic-pr-development.json'
        self.workflow.parent.mkdir()
        self.policy = {'schema': workflow_config.SCHEMA, 'require_remote_preview': True}

    def files(self):
        return {p.relative_to(self.root): (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_ino)
                for p in self.root.rglob('*') if p.is_file()}

    def invalid(self):
        before = self.files()
        for preview in (True, False):
            with self.assertRaises(MigrationError) as error:
                migrate_config(self.root, dry_run=preview)
            self.assertNotIn('sentinel', str(error.exception))
            self.assertEqual(self.files(), before)

    def test_converts_known_settings_and_registry_without_touching_credentials(self):
        env = self.root / '.env'
        contents = 'EVOLIS_ALLOW_LOCAL_CLI_WAKE=1\nMULTICA_TOKEN=synthetic-for-test\n'
        env.write_text(contents, encoding='utf-8')
        registry = {'projects': {'demo': {'repositories': {'primary': 'example/app'},
                                           'match': {'title_prefix': 'Demo |'}}}, 'default_project': 'demo'}
        self.legacy.write_text(json.dumps(registry), encoding='utf-8')
        (self.legacy.parent / 'repositories.json').write_text(json.dumps({'repositories': [
            {'repository': 'example/app', 'repo_dir': 'source', 'workspace_root': 'work'},
        ]}), encoding='utf-8')
        self.workflow.write_text(json.dumps(self.policy), encoding='utf-8')
        before = self.files()
        projects = load_projects(self.root)
        expected = {'allow_local_cli_wake', 'projects', 'workflow_configs.generic-pr-development'}
        with patch('evolis.core.config.migrate.NamedTemporaryFile') as temporary:
            plan = migrate_config(self.root, dry_run=True)
            temporary.assert_not_called()
        self.assertEqual(set(plan), expected)
        self.assertEqual(self.files(), before)
        self.assertEqual(migrate_config(self.root), plan)
        after = self.files()
        self.assertEqual(set(after) - set(before), {Path('evolis.yaml')})
        self.assertEqual({k: after[k] for k in before}, before)
        self.assertEqual(load_document(self.root), {
            **registry, 'allow_local_cli_wake': True, 'workflow_configs': {'generic-pr-development': self.policy},
        })
        self.assertEqual(load_projects(self.root), projects)
        self.assertEqual(migrate_config(self.root), {})
        self.assertEqual(self.files(), after)
        self.target.unlink()
        self.assertEqual(load_projects(self.root), projects)
        self.assertEqual(workflow_config.load_override(self.root, 'generic-pr-development'), self.policy)

    def test_existing_yaml_wins_per_setting_and_per_complete_policy(self):
        self.target.write_text(
            '# keep comment\nallow_local_cli_wake: false\ndashboard: {listen_port: 9000}\nprojects: {}\n'
            'workflow_configs:\n  evolis-development: {schema: evolis.workflow-config/v1, landing_mode: manual}\n',
            encoding='utf-8',
        )
        self.legacy.write_text('not active', encoding='utf-8')
        self.workflow.with_name('evolis-development.json').write_text('not active', encoding='utf-8')
        self.workflow.write_text(json.dumps(self.policy), encoding='utf-8')
        self.env.write_text('EVOLIS_ALLOW_LOCAL_CLI_WAKE=1\nEVOLIS_DASHBOARD_LISTEN_PORT=9999\n'
                            'EVOLIS_DASHBOARD_LISTEN_HOST=localhost\n', encoding='utf-8')
        report = migration_report(self.root)
        self.assertEqual(report['action'], 'update')
        self.assertEqual(report['preserved_settings'], ['allow_local_cli_wake', 'dashboard.listen_port'])
        self.assertEqual(report['migrated'], {'dashboard.listen_host': 'EVOLIS_DASHBOARD_LISTEN_HOST',
                                              'workflow_configs.generic-pr-development': self.workflow.relative_to(
                                                  self.root).as_posix()})
        self.assertIn('# keep comment', self.target.read_text(encoding='utf-8'))
        snap = load_snapshot(self.root, env={})
        self.assertFalse(snap.settings.allow_local_cli_wake)
        self.assertEqual(snap.settings.dashboard.listen_port, 9000)
        self.assertEqual(snap.settings.dashboard.listen_host, 'localhost')
        self.assertEqual(snap.projects.projects, {})
        self.assertEqual(snap.inline_override('generic-pr-development'), self.policy)
        self.assertEqual(snap.inline_override('evolis-development'),
                         {'schema': workflow_config.SCHEMA, 'landing_mode': 'manual'})
        self.assertEqual(migration_report(self.root)['action'], 'unchanged')

    def test_wake_only_from_explicit_env_and_no_credential_interpolation(self):
        self.target.write_text('profile: demo\n', encoding='utf-8')
        self.env.write_text('EVOLIS_ALLOW_LOCAL_CLI_WAKE=1\n', encoding='utf-8')
        explicit = self.root / 'import.env'
        explicit.write_text('EVOLIS_ALLOW_LOCAL_CLI_WAKE=0\nHERMES_PYTHON=${MULTICA_TOKEN}\n'
                            'MULTICA_TOKEN=sentinel\n', encoding='utf-8')
        report = migration_report(self.root, env_file=explicit)
        self.assertNotIn('sentinel', str(report))
        self.assertEqual(load_document(self.root), {'profile': 'demo', 'allow_local_cli_wake': False,
                                                    'hermes_python': '${MULTICA_TOKEN}'})
        with self.assertRaises(MigrationError):
            migrate_config(self.root, env_file=self.root / 'missing')

    def test_unrelated_sources_are_not_imported(self):
        self.env.write_text('MULTICA_TOKEN=sentinel\n', encoding='utf-8')
        (self.legacy.parent / 'multica.json').write_text('sentinel', encoding='utf-8')
        self.legacy.with_suffix('.yaml').write_text('projects: {}', encoding='utf-8')
        before = self.files()
        report = migration_report(self.root)
        self.assertEqual(report['action'], 'unchanged')
        self.assertEqual(report['separate_sources'], ['evolis/multica.json'])
        self.assertNotIn('sentinel', str(report))
        self.assertEqual(self.files(), before)

    def test_invalid_registry_or_workflow_prevents_partial_migration(self):
        self.env.write_text('EVOLIS_ALLOW_LOCAL_CLI_WAKE=1\n', encoding='utf-8')
        for text in ('{"projects": {}, "projects": {}}', '{"projects":{"a":{"repositories":{"a":"x/y"}}}}',
                     '{"projects":{},"token":"sentinel"}'):
            self.legacy.write_text(text, encoding='utf-8')
            self.invalid()
        self.legacy.write_text('{"projects":{}}', encoding='utf-8')
        for text in ('{"schema":"sentinel"}', json.dumps({**self.policy, 'token': 'sentinel'}),
                     json.dumps(self.policy) + ' ' * 65536, '{"schema":1,"schema":2}'):
            self.workflow.write_text(text, encoding='utf-8')
            self.invalid()

    def test_bad_yaml_and_duplicate_dotenv_are_not_repaired(self):
        self.env.write_text('EVOLIS_ALLOW_LOCAL_CLI_WAKE=1\n', encoding='utf-8')
        for text in ('', 'profile: a\nprofile: sentinel', 'workflow_configs: null', 'a: &x [*x]', 'unknown: sentinel'):
            self.target.write_text(text, encoding='utf-8')
            self.invalid()
        self.target.unlink()
        self.env.write_text('EVOLIS_ALLOW_LOCAL_CLI_WAKE=0\nEVOLIS_ALLOW_LOCAL_CLI_WAKE=1', encoding='utf-8')
        self.invalid()

    def test_redirected_files_are_never_used(self):
        old = self.root / 'other'
        old.write_text('{}', encoding='utf-8')
        for path in (self.target, self.legacy, self.env, self.workflow):
            path.symlink_to(old)
            self.invalid()
            self.assertTrue(path.is_symlink())
            path.unlink()
        self.target.symlink_to(self.root / 'missing')
        self.invalid()
        self.assertTrue(self.target.is_symlink())

    def test_publish_failure_preserves_all_files_and_cleans_temporary(self):
        self.legacy.write_text('{"projects":{}}', encoding='utf-8')
        for operation in ('link', 'fsync', 'replace'):
            if operation == 'replace':
                self.target.write_text('profile: demo\n', encoding='utf-8')
            before = self.files()
            failure = patch('evolis.core.config.migrate.os.' + operation, side_effect=OSError('sentinel'))
            with failure, self.assertRaises(MigrationError) as error:
                migrate_config(self.root)
            self.assertNotIn('sentinel', str(error.exception))
            self.assertEqual(self.files(), before)

    def test_concurrent_yaml_creation_or_edit_is_not_overwritten(self):
        self.legacy.write_text('{"projects":{}}', encoding='utf-8')
        for value in ('first', 'second'):
            text = f'profile: {value}\n'
            race = patch('evolis.core.config.migrate.os.fsync',
                         side_effect=lambda _fd, t=text: self.target.write_text(t))
            with race, self.assertRaises(MigrationError):
                migrate_config(self.root)
            self.assertEqual(self.target.read_text(), text)

    def test_conflict_leaves_both_registries_unchanged(self):
        self.legacy.write_text('{"projects":{}}', encoding='utf-8')
        new = self.legacy.with_suffix('.yaml')
        new.write_text('projects: {}\n', encoding='utf-8')
        with self.assertRaisesRegex(MigrationError, 'Refusing to replace'):
            migrate_config(self.root)
        self.assertTrue(self.legacy.is_file())
        self.assertEqual(new.read_text(encoding='utf-8'), 'projects: {}\n')
        self.assertFalse(self.legacy.with_suffix('.json.bak').exists())

    def test_invalid_input_has_no_value_in_diagnostic(self):
        (self.root / '.env').write_text('EVOLIS_ALLOW_LOCAL_CLI_WAKE=invalid-sentinel\n', encoding='utf-8')
        with self.assertRaises(MigrationError) as error:
            migrate_config(self.root)
        self.assertNotIn('invalid-sentinel', str(error.exception))
        self.assertFalse((self.root / 'evolis.yaml').exists())
