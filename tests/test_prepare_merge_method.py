from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from evolis.connectors.git.workspace import EVOLIS_REPO, WorkspaceError
from evolis.core.config import workflow_config as config
from evolis.workflows.development import builtin_pipeline as pipeline, development_entry as entry


def repo_settings(repo, **overrides):
    return {'full_name': repo, 'allow_merge_commit': True, 'allow_squash_merge': True,
            'allow_rebase_merge': False, **overrides}


def mock_prepare_reads(repo, base):
    return patch.multiple(pipeline.gh, _remote=Mock(return_value=base), _gh=Mock(return_value=repo_settings(repo)))


class PrepareMergeMethodTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.profile = Path(temporary.name)
        self.base = 'a' * 40
        self.branch = 'work-prepare'
        self.authorize = Mock()

    def prepare(self, workflow, repo, frozen):
        snapshot = {'definition': {'id': workflow, 'tasks': [{'id': 'report', 'task': {'tools': [pipeline.REPORT]}}]},
                    'execution_scope': {'repository': repo, 'workflow_config': frozen},
                    'task_states': {}, 'decisions': []}
        return pipeline.execute(self.profile, snapshot, self.profile, pipeline.PREPARE,
                                {'branch': self.branch}, self.authorize)

    def test_checks_frozen_repository_override_and_does_not_fall_back(self):
        repo = 'Org/repo'
        config.save_override(self.profile, entry.GENERIC, {'schema': config.SCHEMA,
                             'repository_landing': {'org/REPO': {'merge_method': 'rebase'}}})
        frozen = config.load_effective(self.profile, entry.GENERIC, repo)
        config.save_override(self.profile, entry.GENERIC, {'schema': config.SCHEMA})
        with (patch.object(pipeline.gh, '_origin'), patch.object(pipeline.gh, '_cli') as cli,
              patch.object(pipeline.gh, '_remote', return_value=self.base) as remote,
              patch.object(pipeline, '_branch', return_value=self.base)):
            for response, error in (
                (repo_settings(repo), "required merge method 'rebase'"),
                (repo_settings(repo, allow_rebase_merge='true'), 'Could not verify allowed merge methods'),
                (repo_settings('Elsewhere/repo', allow_rebase_merge=True), 'Could not verify GitHub repository identity'),
            ):
                with self.subTest(error=error):
                    cli.return_value = response
                    with self.assertRaisesRegex(WorkspaceError, error):
                        self.prepare(entry.GENERIC, repo, frozen)
                    remote.assert_not_called()
            cli.reset_mock()
            cli.return_value = repo_settings(repo.lower(), allow_rebase_merge=True, allow_merge_commit=False)
            result = self.prepare(entry.GENERIC, repo, frozen)
            self.assertTrue(result['ready'])
            cli.assert_called_once_with(['gh', 'api', '--hostname', 'github.com', '--method', 'GET', f'repos/{repo}'],
                                        'GitHub API', self.profile, data=None)
        self.authorize.assert_not_called()

    def test_heat_test_keeps_squash_requirement(self):
        frozen = config.load_effective(self.profile, entry.EVOLIS, EVOLIS_REPO)
        with (patch.object(pipeline.gh, '_origin'),
              patch.object(pipeline.gh, '_gh', return_value=repo_settings(EVOLIS_REPO, allow_squash_merge=False)) as api,
              patch.object(pipeline.gh, '_remote') as remote):
            with self.assertRaisesRegex(WorkspaceError, "required merge method 'squash'"):
                self.prepare(entry.EVOLIS, EVOLIS_REPO, frozen)
            api.reset_mock()
            frozen['landing']['merge_method'] = 'merge'
            with self.assertRaisesRegex(WorkspaceError, 'requires the squash merge method'):
                self.prepare(entry.EVOLIS, EVOLIS_REPO, frozen)
            api.assert_not_called()
            remote.assert_not_called()
        self.authorize.assert_not_called()
