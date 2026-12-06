import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from ruamel.yaml import YAML

from evolis.core.config.migrate import MigrationError, migrate_config


class ConfigMigrationTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / 'evolis').mkdir()
        self.legacy = self.root / 'evolis/projects.json'

    def test_converts_known_settings_and_registry_without_touching_credentials(self):
        env = self.root / '.env'
        contents = 'EVOLIS_ALLOW_LOCAL_CLI_WAKE=1\nMULTICA_TOKEN=synthetic-for-test\n'
        env.write_text(contents, encoding='utf-8')
        registry = {'projects': {'demo': {'repositories': {'primary': 'example/app'},
                                           'match': {'title_prefix': 'Demo |'}}}, 'default_project': 'demo'}
        self.legacy.write_text(json.dumps(registry), encoding='utf-8')
        result = migrate_config(self.root)
        self.assertEqual(set(result), {'config', 'projects'})
        self.assertEqual(env.read_text(encoding='utf-8'), contents)
        yaml = YAML(typ='safe')
        self.assertEqual(yaml.load((self.root / 'evolis.yaml').read_text(encoding='utf-8')),
                         {'allow_local_cli_wake': True})
        self.assertEqual(yaml.load(self.legacy.with_suffix('.yaml').read_text(encoding='utf-8')), registry)
        self.assertEqual(json.loads(self.legacy.with_suffix('.json.bak').read_text(encoding='utf-8')), registry)
        self.assertFalse(self.legacy.exists())
        self.assertEqual(migrate_config(self.root), {})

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
