from copy import deepcopy
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from evolis.asset_install import AssetManager, CAPABILITIES
from evolis import builtin_development as dev
from evolis.checkout import BUILTIN_ACCEPTANCE, Checkout
from evolis.multica_intake import BIND
from evolis.session_binding import Caller, SessionBinding
from evolis.task_tools import dispatch_task_tool
from evolis.workspace import WorkspaceError


LEGACY_WORKFLOWS = {'evolis-development': "schema: evolis.workflow/v1\nid: evolis-development\nworkspace: git\ntasks:\n  - {id: prepare, uses: prepare-development, rely: [], prompt: '从已同步的远端 develop 开始。由获准发布者从同一基线登记一个新的 release-* 热测目标。'}\n  - {id: develop, uses: develop-change, rely: [prepare], prompt: '遵循仓库设计模式，并在同一候选内按热测目标调整包版本。'}\n  - {id: verify, uses: verify-change, rely: [develop], prompt: '在 JSON 验证报告中同时写入 develop 已登记的完整 head_sha。'}\n  - {id: acceptance, uses: targeted-environment-test, rely: [verify]}\n  - {id: review, uses: verify-pr-review, rely: [acceptance], prompt: '只向已登记的 release-* 提 PR；不直推或向 develop/main 提 PR。'}\n  - {id: landing, uses: verify-pr-landing, rely: [review], prompt: '由获准发布者执行 Squash。晋级及发布验装是独立动作。'}\n", 'generic-pr-development': "schema: evolis.workflow/v1\nid: generic-pr-development\nworkspace: git\ntasks:\n  - {id: prepare, uses: prepare-development, rely: [], prompt: '以普通仓库的远端 main 为起点。'}\n  - {id: develop, uses: develop-change, rely: [prepare]}\n  - {id: verify, uses: verify-change, rely: [develop], prompt: '在 JSON 验证报告中同时写入 develop 已登记的完整 head_sha。'}\n  - {id: review, uses: verify-pr-review, rely: [verify], prompt: '目标固定为 main；无需 Evolis 发版分支或 Multica。'}\n  - {id: landing, uses: verify-pr-landing, rely: [review]}\n"}

def git(cwd, *args):
    return subprocess.check_output(['git', *args], cwd=cwd, text=True).strip()


class _DevelopmentFixture(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-q', '-b', 'main')
        git(self.repo, 'config', 'user.name', 'Fixture')
        git(self.repo, 'config', 'user.email', 'fixture@example.invalid')
        (self.repo / 'change.txt').write_text('base\n', encoding='utf-8')
        git(self.repo, 'add', 'change.txt')
        git(self.repo, 'commit', '-qm', 'base')
        self.base = git(self.repo, 'rev-parse', 'HEAD')
        self.remote = self.root / 'remote.git'
        git(self.root, 'clone', '-q', '--bare', str(self.repo), str(self.remote))
        git(self.repo, 'remote', 'add', 'origin', str(self.remote))
        self.profile = self.root / 'profile'
        self.profile.mkdir()
        (self.profile / '.env').write_text('TEST_REPO_DIR=../repo\nWORKSPACE_ROOT=../trees\n', encoding='utf-8')
        self.manager = AssetManager(self.profile, package_version='fixture')
        self.manager.catalog['workflow'].update({k: v.encode() for k, v in LEGACY_WORKFLOWS.items()})
        self.caller = Caller('fixture-session', 'fixture-route')
        self.binding = SessionBinding(self.profile)
        self.checkout = Checkout(self.binding, BUILTIN_ACCEPTANCE)

    def submit(self, task, action, metadata=None, evidence=None, accepted=True):
        result = self.checkout.submit(self.caller, task, action, metadata, evidence)
        self.assertEqual(result['accepted'], accepted, result)
        return result

    def call(self, task, tool, **args):
        return dispatch_task_tool(self.binding, self.caller, task, tool, args)

    def report(self, name, data, ref='report.json'):
        folder = self.profile / 'evolis' / 'evidence' / self.run_id
        path = folder / ref
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding='utf-8')
        return {name: {'kind': 'file', 'ref': ref}}

    def start(self, workflow):
        self.manager.mutate('add', workflow)
        slug = 'HuAzurestar/hermes-evolis' if workflow == dev.EVOLIS else 'Example/Project'
        git(self.repo, 'remote', 'set-url', 'origin', f'https://github.com/{slug}.git')
        self.run_id = self.binding.run(self.caller, {'workflow_name': workflow}, CAPABILITIES)['run_id']
        self.cwd = self.root / 'trees' / self.run_id
        git(self.cwd, 'remote', 'set-url', 'origin', str(self.remote))
        git(self.cwd, 'switch', '-qc', 'work-demo')
        self.submit('prepare', 'claim')
        self.submit('prepare', 'success', {'baseline': self.base, 'branch': 'work-demo'})
        self.submit('develop', 'claim')
        (self.cwd / 'change.txt').write_text('candidate\n', encoding='utf-8')
        git(self.cwd, 'commit', '-qam', 'change')
        self.head = git(self.cwd, 'rev-parse', 'HEAD')
        self.submit('develop', 'success', {'head_sha': self.head})
        self.submit('verify', 'claim')
        result = subprocess.run(['git', 'diff', '--check', self.base, self.head], cwd=self.cwd, check=True)
        for sha, accepted in ((self.base, False), (self.head, True)):
            self.submit('verify', 'success', evidence=self.report('verification_report', {
                'command': 'git diff --check', 'exit_code': result.returncode, 'head_sha': sha,
            }), accepted=accepted)

    def targeted_report(self):
        return {'head_sha': self.head, 'environment': {'host': 'fixture', 'platform': 'windows', 'port': 18065,
                'profile': 'fixture-qa', 'reachability_evidence': 'fixture-network-log',
                'isolated_profile': True, 'independent_port': True}, 'cases': [{
                'kind': 'workflow', 'scenario': 'read persisted next task', 'verdict': 'pass', 'evidence': 'fixture-run-id'}]}


class BundledDevelopmentTests(_DevelopmentFixture):
    def test_shared_verification_survives_removing_one_asset(self):
        for name in (dev.GENERIC, dev.EVOLIS):
            self.manager.mutate('add', name)
        self.manager.mutate('remove', dev.GENERIC)
        self.assertTrue((self.profile / 'task' / 'verify-change.yaml').is_file())
        self.assertTrue((self.profile / 'workflow' / f'{dev.EVOLIS}.yaml').is_file())

    def test_generic_run_exact_review_then_real_git_landing(self):
        self.start(dev.GENERIC)
        policy = self.profile / 'evolis' / f'{dev.GENERIC}.json'
        policy.write_text(json.dumps({'repository': 'Example/Project', 'reviewer': 'Reviewer'}), encoding='utf-8')
        git(self.cwd, 'push', '-q', 'origin', 'work-demo')
        self.submit('review', 'claim')
        pr = {'number': 4, 'state': 'open', 'merged': False, 'draft': False, 'user': {'login': 'Author'},
              'base': {'ref': 'main', 'repo': {'full_name': 'Example/Project'}},
              'head': {'ref': 'work-demo', 'sha': self.head, 'repo': {'full_name': 'Example/Project'}}}
        row = {'state': 'APPROVED', 'id': 1, 'commit_id': self.base, 'user': {'login': 'Reviewer'}}
        # Git uses a real disposable remote; only GitHub provider reads and canonical origin are substituted.
        raw_git = dev._git
        def local_git(cwd, *args):
            if args[:3] == ('remote', 'add', 'origin'):
                args = (*args[:3], str(self.remote))
            return raw_git(cwd, *args)
        with (patch.object(dev.gh, '_origin'), patch.object(dev, '_git', side_effect=local_git),
              patch.object(dev.gh, '_gh', return_value=pr), patch.object(dev.gh, '_cli', return_value=[[row]])):
            refused = self.call('review', dev.REVIEW, pr_number=4)
            self.assertIn('exact current head', refused['error'])
            self.submit('review', 'success', {'call_id': refused['call_id']}, accepted=False)
            row['commit_id'] = self.head
            receipt = self.call('review', dev.REVIEW, pr_number=4)
            self.assertTrue(receipt.get('ready'), receipt)
            self.submit('review', 'success', {'call_id': receipt['call_id']})
            self.submit('landing', 'claim')
            self.assertIn('Waiting', self.call('landing', dev.LANDING)['error'])
            git(self.repo, 'merge', '--no-ff', '--no-edit', 'work-demo')
            landed = git(self.repo, 'rev-parse', 'HEAD')
            git(self.repo, 'push', '-q', 'origin', 'main')
            pr.update(state='closed', merged=True, merge_commit_sha=landed)
            landed_receipt = self.call('landing', dev.LANDING)
            self.assertEqual(landed_receipt.get('merge_sha'), landed, landed_receipt)
            self.submit('landing', 'success', {'call_id': landed_receipt['call_id']})
        self.assertEqual(git(self.remote, 'show', 'main:change.txt'), 'candidate')
        self.assertEqual(set(self.binding.store.read(self.run_id)['task_states'].values()), {'S'})

    def test_evolis_run_targeted_evidence_and_role_policy(self):
        self.start(dev.EVOLIS)
        self.submit('acceptance', 'claim')
        self.assertIn('verified Run issue binding', self.call('acceptance', dev.ROLE, role='qa-windows')['error'])
        data = self.targeted_report()
        data['environment']['independent_port'] = False
        self.submit('acceptance', 'success', evidence=self.report('targeted_test', data), accepted=False)
        data['environment']['independent_port'] = True
        self.submit('acceptance', 'success', evidence=self.report('targeted_test', data))
        self.assertEqual(self.binding.store.read(self.run_id)['task_states']['review'], 'P')

    def test_role_mapping_is_reusable_without_git_and_never_switches_workspace(self):
        scope = '00000000-0000-4000-8000-000000000001'
        issue = '00000000-0000-4000-8000-000000000002'
        agent = '00000000-0000-4000-8000-000000000003'
        folder = self.profile / 'evolis'
        folder.mkdir()
        (folder / 'multica-roles.json').write_text(json.dumps({'multica_workspace_id': scope, 'roles': {
            'doc-build': {'agent_id': agent, 'platform': 'windows'},
        }}), encoding='utf-8')
        snapshot = {'decisions': [{'kind': 'task_tool_finished', 'tool_name': BIND, 'status': 'ok',
                                   'multica_binding': {'workspace_id': scope, 'issue_id': issue}}]}
        self.assertEqual(dev.resolve_role(self.profile, snapshot, None, {'role': 'doc-build'}), {
            'workspace_id': scope, 'issue_id': issue, 'role': 'doc-build', 'platform': 'windows', 'agent_id': agent,
        })
        snapshot['decisions'][0]['multica_binding']['workspace_id'] = agent
        with self.assertRaisesRegex(WorkspaceError, 'workspace must match'):
            dev.resolve_role(self.profile, snapshot, None, {'role': 'doc-build'})


class RemotePreviewGateTests(_DevelopmentFixture):
    def test_remote_preview_opt_in_requires_valid_evidence(self):
        self.start(dev.EVOLIS)
        self.submit('acceptance', 'claim')
        data = self.targeted_report()

        def refused(report, reason, metadata=None, ref='report.json'):
            result = self.submit('acceptance', 'success', metadata,
                                 self.report('targeted_test', report, ref), accepted=False)
            self.assertEqual(result['receipt']['to'], 'R')
            self.assertIn(reason, ' '.join(result['receipt']['missing']))

        refused(data, 'non-production Profile', {'require_remote_preview': True})
        refused({**data, 'require_remote_preview': 'true'}, 'JSON boolean')
        refused({**data, 'require_remote_preview': True}, 'non-production Profile')

        # The config is a Profile-relative opt-in marker; its content is not read.
        (self.profile / 'evolis' / 'preview.json').write_text('{}', encoding='utf-8')
        ref = f'nested/evolis/evidence/{self.run_id}/report.json'
        refused({**data, 'require_remote_preview': False}, 'non-production Profile',
                {'require_remote_preview': False}, ref)

        url = 'https://preview.example.com/qa'
        data['environment']['production_profile'] = False
        data['environment']['public_url'] = url
        data['remote_preview'] = {'handoff_summary': f'QA link:\n{url}',
                                  'external_reachability': {'url': url, 'status': 'pass',
                                                            'http_status': 200,
                                                            'checked_from': 'fixture device', 'evidence': 'fixture log'},
                                  'cleanup': {'status': 'completed', 'evidence': 'fixture cleanup log'}}
        for url_value in ('[Open Preview](https://preview.example.com/qa)', 'https://localhost/qa',
                          'http://127.0.0.1:18065', 'https://[::1]/qa', 'http://192.168.1.8/qa',
                          'https://preview.local/qa', 'https://preview.example.com:65536/qa',
                          'https://user@preview.example.com/qa', '/qa'):
            with self.subTest(public_url=url_value):
                bad = deepcopy(data)
                bad['environment']['public_url'] = bad['remote_preview']['external_reachability']['url'] = url_value
                refused(bad, 'bare, full public HTTP(S) public_url')
        hidden = deepcopy(data)
        hidden['remote_preview']['handoff_summary'] = f'[QA]({url})'
        refused(hidden, 'line by itself')

        for section, key, value, reason in (
            ('environment', 'profile', 'production', 'non-production Profile'),
            ('environment', 'production_profile', True, 'non-production Profile'),
            ('external_reachability', 'url', url + '/', 'exact public_url'),
            ('external_reachability', 'status', 'fail', 'passing external reachability'),
            ('external_reachability', 'checked_from', ' ', 'separate client'),
            ('external_reachability', 'evidence', None, 'passing external reachability'),
            ('external_reachability', 'http_status', 502, 'passing external reachability'),
            ('cleanup', 'status', 'pending', 'scoped preview cleanup'),
            ('cleanup', 'evidence', '', 'scoped preview cleanup'),
        ):
            with self.subTest(section=section, key=key):
                bad = deepcopy(data)
                target = bad['environment'] if section == 'environment' else bad['remote_preview'][section]
                target[key] = value
                refused(bad, reason)
        refused({**data, 'head_sha': self.base}, 'exact candidate')

        with (patch('socket.getaddrinfo', side_effect=AssertionError('no DNS')),
              patch('socket.create_connection', side_effect=AssertionError('no URL fetch'))):
            self.submit('acceptance', 'success', evidence=self.report('targeted_test', data, ref))
