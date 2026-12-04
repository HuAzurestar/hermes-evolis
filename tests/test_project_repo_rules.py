import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from evolis.project_context import (
    PROJECTS, PROJECTS_YAML, freeze_project_context, load_projects, matched_projects,
    project_repository, project_route,
)
from evolis.workspace import WorkspaceError


PROJECT_A = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
PROJECT_B = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
WORKSPACE = 'cccccccc-cccc-cccc-cccc-cccccccccccc'
TRACKER_ROUTE = {'connection': 'local', 'workspace_id': WORKSPACE, 'project_id': PROJECT_A}


class ProjectRepoRuleTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.json = self.root / PROJECTS
        self.yaml = self.root / PROJECTS_YAML
        self.json.parent.mkdir()
        self.data = {
            'default_project': 'legacy',
            'global': {'hosts': 'shared-host', 'repositories': 'app'},
            'projects': {
                'zeta': {
                    'repositories': {'app': 'example/zeta'},
                    'match': {'multica_project_id': [PROJECT_A, PROJECT_B], 'issue_prefix': 'POLA',
                              'title_prefix': ['Ship ', 'Patch:'], 'label': 'Urgent'},
                },
                'alpha': {'repositories': {'app': 'example/alpha'}, 'match': {'label': ['urgent', 'bug']}},
                'legacy': {'repositories': {'app': 'example/legacy'}, 'multica': [TRACKER_ROUTE]},
            },
        }

    def load_json(self):
        self.json.write_text(json.dumps(self.data), encoding='utf-8')
        return load_projects(self.root)

    def test_rules_are_any_of_and_return_sorted_distinct_projects(self):
        registry = self.load_json()
        cases = (
            ({'identifier': 'pola-213'}, ('zeta',)),
            ({'routing_title': 'sHiP a release'}, ('zeta',)),
            ({'routing_title': 'pAtCh: a regression'}, ('zeta',)),
            ({'routing_labels': ['unknown', 'BUG']}, ('alpha',)),
            ({'routing_labels': ['URGENT'], 'identifier': 'POLA-213', 'routing_title': 'Ship now'},
             ('alpha', 'zeta')),
            ({'identifier': 'POLAR-213', 'routing_title': 'Please Ship now',
              'routing_labels': ['very urgent', 'bugfix']}, ()),
            ({'identifier': 'POLA-X', 'routing_title': 'Shipment'}, ()),
            ({'routing_labels': 'urgent', 'routing_title': 3}, ()),
            (None, ()),
        )
        for issue, expected in cases:
            with self.subTest(issue=issue):
                self.assertEqual(matched_projects(registry, issue), expected)

    def test_uuid_rules_use_routing_project_id_before_legacy_id(self):
        registry = self.load_json()
        self.assertEqual(project_route(registry, TRACKER_ROUTE), 'legacy')
        self.assertEqual(matched_projects(registry, TRACKER_ROUTE), ('zeta',))
        self.assertEqual(matched_projects(registry, {'routing_project_id': PROJECT_B}), ('zeta',))
        self.assertEqual(matched_projects(registry, {**TRACKER_ROUTE, 'routing_project_id': None}), ('zeta',))
        self.assertEqual(matched_projects(registry, {**TRACKER_ROUTE, 'routing_project_id': WORKSPACE}), ())
        self.assertEqual(matched_projects(registry, {'routing_project_id': PROJECT_A.upper()}), ())

    def test_default_is_validated_without_freezing_routing_config_as_resources(self):
        registry = self.load_json()
        global_defaults, _, _ = registry
        self.assertEqual(global_defaults['default_project'], 'legacy')
        self.assertEqual(matched_projects(registry, {'identifier': 'OTHER-2'}), ())
        repository = project_repository(registry, 'zeta')
        frozen = freeze_project_context(registry, 'zeta', 'flow', repository)
        self.assertEqual(frozen, {'project': 'zeta', 'workflow_config': 'flow',
                                  'resources': {'hosts': 'shared-host', 'repositories': 'example/zeta'}})
        for default in ('unknown', 'ZETA', '', None, ['legacy']):
            with self.subTest(default=default), self.assertRaisesRegex(WorkspaceError, r'^Invalid evolis/projects\.json\.$'):
                self.data['default_project'] = default
                self.load_json()

    def test_invalid_match_rules_fail_closed_and_redact_values(self):
        for rules in ({}, [], None, {'token': 'private-sentinel'}, {'title_prefix': '  '},
                      {'issue_prefix': 'POLA-213'}, {'multica_project_id': PROJECT_A.upper()},
                      {'label': []}, {'label': ['ok', 42]}, {'label': [['nested']]}, {'label': {'a': 'b'}}):
            with self.subTest(rules=rules), self.assertRaisesRegex(WorkspaceError, r'^Invalid evolis/projects\.json\.$'):
                self.data['projects']['zeta']['match'] = rules
                self.load_json()

    def test_yaml_supports_the_same_model_and_dual_configuration_is_rejected(self):
        self.yaml.write_text('''\
default_project: evolis
projects:
  evolis:
    repositories:
      app: example/evolis
    match:
      issue_prefix: POLA
      label: [bug, urgent]
''', encoding='utf-8')
        registry = load_projects(self.root)
        self.assertEqual(registry[0]['default_project'], 'evolis')
        self.assertEqual(matched_projects(registry, {'identifier': 'POLA-213'}), ('evolis',))
        self.assertEqual(matched_projects(registry, {'routing_labels': ['BUG']}), ('evolis',))
        self.json.write_text('{}', encoding='utf-8')
        with self.assertRaisesRegex(WorkspaceError, r'^Configure only one of evolis/projects\.json or evolis/projects\.yaml\.$'):
            load_projects(self.root)

    def test_invalid_yaml_fails_closed_and_redacts_parser_diagnostics(self):
        for raw in ('projects: {}\nprojects: {private-sentinel: {}}', 'projects: [private-sentinel',
                    'projects: !unsupported private-sentinel', 'projects: {<<: {private-sentinel: {}}}',
                    'projects: {}\ndefault_project: private-sentinel',
                    'projects: {evolis: {repositories: {app: example/evolis}, match: {label: true}}}'):
            with self.subTest(raw=raw), self.assertRaisesRegex(WorkspaceError, r'^Invalid evolis/projects\.yaml\.$'):
                self.yaml.write_text(raw, encoding='utf-8')
                load_projects(self.root)
