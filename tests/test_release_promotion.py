import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from evolis import release_promotion as promotion
from evolis.task_tools import preflight_task_tool
from evolis.workspace import WorkspaceError


class ReleasePromotionTests(unittest.TestCase):
    def git(self, *args):
        return subprocess.check_output(['git', *args], cwd=self.work, text=True, stderr=subprocess.PIPE).strip()

    def version(self, version):
        (self.work / 'pyproject.toml').write_text(f'[project]\nname = "fixture"\nversion = "{version}"\n')

    def commit(self, message):
        self.git('add', '.')
        self.git('commit', '-m', message)
        return self.git('rev-parse', 'HEAD')

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name) / 'work'
        self.work.mkdir()
        self.git('init', '-b', 'develop')
        self.git('config', 'user.name', 'Fixture')
        self.git('config', 'user.email', 'fixture@example.invalid')
        self.git('init', '--bare', str(Path(tmp.name) / 'origin.git'))
        self.git('remote', 'add', 'origin', str(Path(tmp.name) / 'origin.git'))
        self.version('0.2.10')
        (self.work / 'shared.txt').write_text('common\n')
        self.commit('base')
        self.source = 'release-20261129035249-736'
        self.tag = '0.2.10.20261129035249.736'
        self.git('switch', '-c', self.source)
        self.version('0.2.10.post20261129035249+g736')
        (self.work / 'shared.txt').write_text('from heat\n')
        self.heat = self.commit('heat')
        self.git('tag', '-a', self.tag, '-m', 'fixed heat tag')
        self.git('push', 'origin', self.source, self.tag)
        self.git('switch', 'develop')
        self.version('0.2.11')
        (self.work / 'shared.txt').write_text('from develop\n')
        self.base = self.commit('advance develop')
        self.git('push', 'origin', 'develop')

    def test_real_conflict_resolution_tag_race_and_ancestry(self):
        with self.assertRaisesRegex(WorkspaceError, 'not present'):
            promotion.prepare(self.work, 'owner/repo', 'release-20261129035249-737', 'develop')
        plan = promotion.prepare(self.work, 'owner/repo', self.source, 'develop')
        self.assertIn('shared.txt', plan['conflicts'])
        self.assertEqual((plan['source_sha'], plan['base_sha'], plan['version']), (self.heat, self.base, '0.2.12'))
        with self.assertRaisesRegex(WorkspaceError, 'conflict resolution'):
            promotion.validate_head(self.work, plan)
        self.version(plan['version'])
        (self.work / 'shared.txt').write_text('both changes\n')
        head = self.commit('resolve conflict and bump preview')
        tree = self.git('rev-parse', 'HEAD^{tree}')
        self.assertEqual(promotion.validate_head(self.work, plan), (head, tree))
        self.assertEqual(promotion.tag_commit(self.work, self.tag), self.heat)
        self.git('tag', plan['version'])
        self.git('push', 'origin', plan['version'])
        with self.assertRaisesRegex(WorkspaceError, 'occupied'):
            promotion.validate_head(self.work, plan)
        self.assertEqual(self.git('ls-remote', 'origin', 'refs/heads/' + self.source).split()[0], self.heat)

    def test_version_and_preflight_do_not_accept_other_targets_or_workflows(self):
        self.assertEqual(promotion.select_version('0.2', 'main', {'0.3', 'latest', self.tag}), '0.4')
        with self.assertRaisesRegex(WorkspaceError, 'occupied'):
            promotion.select_version('0.2.11', 'develop', {'0.2.12'})
        self.assertIsNotNone(preflight_task_tool('evolis-development', 'prepare-promote', promotion.PREPARE, 'git'))
        self.assertIsNone(preflight_task_tool(promotion.WORKFLOW, 'prepare-promote', promotion.PREPARE, 'git'))

    def test_real_merge_landing_with_simulated_github(self):
        repo = promotion.EVOLIS_REPO
        plan = promotion.prepare(self.work, repo, self.source, 'develop')
        self.version(plan['version'])
        (self.work / 'shared.txt').write_text('combined\n')
        head = self.commit('resolve and bump')
        tree = self.git('rev-parse', 'HEAD^{tree}')
        self.git('push', 'origin', plan['branch'])
        snapshot = {'task_states': {promotion.STAGES[promotion.PREPARE]: 'S'}, 'decisions': []}
        def record(tool, result, success):
            task = promotion.STAGES[tool]
            call = f'call-{len(snapshot["decisions"])}'
            snapshot['decisions'].append(dict(kind='task_tool_finished', tool_name=tool, status='ok', call_id=call, result=result))
            if success:
                snapshot['task_states'][task] = 'S'
                snapshot['decisions'].append(dict(kind='checkout', task_name=task, action='success', to='S',
                                                  metadata={'call_id': call}))
        record(promotion.PREPARE, plan, True)
        number = 9
        pr = {'number': number, 'state': 'open', 'merged': False,
              'head': {'sha': head, 'ref': plan['branch'], 'repo': {'full_name': repo}},
              'base': {'sha': self.base, 'ref': 'develop', 'repo': {'full_name': repo}}}
        def stage(tool, args):
            return promotion.execute(None, snapshot, self.work, tool, args, lambda **_: None)
        with (patch.object(promotion, 'github_origin', return_value=('fixture', repo)),
              patch.object(promotion.gh, '_origin'), patch.object(promotion.gh, '_gh', return_value=pr),
              patch.object(promotion, 'test_candidate') as test,
              patch('evolis.builtin_pipeline._release_ci', return_value={'id': 5, 'status': 'completed', 'conclusion': 'success'}),
              patch.object(promotion, 'check_ci_tree') as ci_tree):
            with self.assertRaisesRegex(WorkspaceError, 'full suite'):
                stage(promotion.VERIFY, {'pr_number': number})
            tested = stage(promotion.VERIFY, {})
            test.assert_called_once_with(self.work, head)
            record(promotion.VERIFY, {**tested, 'tree_sha': '0' * 40}, False)
            with self.assertRaisesRegex(WorkspaceError, 'full suite'):
                stage(promotion.VERIFY, {'pr_number': number})
            record(promotion.VERIFY, tested, False)
            verified = stage(promotion.VERIFY, {'pr_number': number})
            record(promotion.VERIFY, verified, True)
            self.assertEqual(stage(promotion.LAND, {})['state'], 'authorized_publisher_required')
            self.git('switch', 'develop')
            self.git('merge', '--no-ff', '--no-edit', head)
            merged = self.git('rev-parse', 'HEAD')
            self.assertEqual(self.git('rev-parse', 'HEAD^{tree}'), tree)
            self.git('push', 'origin', 'develop')
            pr.update(state='closed', merged=True, merge_commit_sha=merged)
            self.assertEqual(stage(promotion.LAND, {})['state'], 'fixed_tag_pending')
            self.git('tag', plan['version'])
            self.git('push', 'origin', plan['version'])
            landed = stage(promotion.LAND, {})
            self.assertEqual((landed['ready'], landed['merge_sha'], landed['fixed_tag']), (True, merged, plan['version']))
            self.assertFalse(landed['channel_points_to_merge'])
            ci_tree.assert_called_with(self.work, verified, {'id': 5, 'status': 'completed', 'conclusion': 'success'})
        self.assertEqual(promotion.tag_commit(self.work, self.tag), self.heat)
        self.assertEqual(self.git('ls-remote', 'origin', 'refs/heads/' + self.source).split()[0], self.heat)

    def test_publish_approval_is_candidate_specific_and_expiring(self):
        import time
        facts = dict(repository=promotion.EVOLIS_REPO, base_branch='develop', base_sha='a'*40,
                     branch='release-promote-develop-20261129035249-abc', head_sha='b'*40, tree_sha='c'*40)
        task, binding, claim = promotion.STAGES[promotion.VERIFY], 'binding', 'claim'
        snapshot = {'definition': {'id': promotion.WORKFLOW}, 'control': {'binding': {'binding_id': binding},
                    'stop_revision': 0, 'claims': {task: {'claim_id': claim}}}, 'decisions': []}
        scope = dict(task_name=task, claim_id=claim, binding_id=binding)
        offered = promotion.approval(snapshot, 'publish', facts)
        self.assertIsNotNone(offered)
        snapshot['decisions'].append(dict(kind='task_tool_finished', tool_name=promotion.VERIFY, status='ok',
                                          call_id='exact', result=offered, **scope))
        self.assertEqual(promotion.approval_context(snapshot, task, claim, offered['clarify']['questions']), 'exact')
        snapshot['decisions'].append(dict(kind='clarify_result', development_approval='exact', stop_revision=0, **scope))
        self.assertIsNone(promotion.approval(snapshot, 'publish', facts))
        self.assertIsNotNone(promotion.approval(snapshot, 'publish', {**facts, 'head_sha': 'd'*40}))
        with patch.object(time, 'time', return_value=offered['authorization']['expires']):
            self.assertIsNotNone(promotion.approval(snapshot, 'publish', facts))

    def test_wrong_heat_tag_refused(self):
        self.git('tag', '-f', self.tag, self.base)
        self.git('push', '--force', 'origin', self.tag)
        with self.assertRaisesRegex(WorkspaceError, 'fixed heat tag'):
            promotion.pin_heat(self.work, self.source)
