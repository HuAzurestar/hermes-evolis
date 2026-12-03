import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from evolis import builtin_math_paper as paper, lifecycle, math_role_dispatch as roles, math_workflow as workflow
from evolis.workspace import WorkspaceError


def uid(n):
    return f'00000000-0000-4000-8000-{n:012d}'


IDENTITY = dict(workspace_id=uid(1), issue_id=uid(2), comment_id=uid(3), attachment_id=uid(4),
                repository='owner/paper', pr_number=42, head_sha='f' * 40)
NEW_PROOF = 'b' * 40
OLD_HEAD = 'a' * 40


def receipt(task, tool, result, *, call='call', claim='claim'):
    return dict(kind='task_tool_finished', task_name=task, tool_name=tool, result=result, status='ok',
                call_id=call, claim_id=claim, binding_id='binding')


def accepted(task, tool, result, *, call='call'):
    return [receipt(task, tool, result, call=call), dict(kind='checkout', task_name=task, action='success',
            to='S', metadata={'call_id': call}, claim_id='claim', binding_id='binding')]


class MathReviewRegressions(unittest.TestCase):
    def test_python_portable_names_keep_windows_device_guards(self):
        self.assertTrue(paper._portable_path('proofs/论文.tex'))
        for name in ('CONIN$.tex', 'LPT².tex', 'AUX .tex', 'NUL.tex', 'paper./main.tex', 'x/../main.tex'):
            with self.subTest(name=name):
                self.assertFalse(paper._portable_path(name))

    def test_math_modules_are_copied_on_managed_install(self):
        with TemporaryDirectory() as tmp:
            profile = Path(tmp)
            manager = lifecycle.Installation(profile, Path(sys.executable))
            manager.copy_payload()
            for name in ('builtin_math_paper.py', 'math_workflow.py', 'math_pdf_candidate.py', 'math_role_dispatch.py'):
                with self.subTest(name=name):
                    self.assertEqual((manager.plugin / name).read_bytes(), lifecycle.payload_bytes(name))

    def test_revision_reason_and_lean_summary_fit_the_dispatch_envelope(self):
        reason = '理由👩\u200d🔬\n"@<' * 500
        reason = (reason + '文' * 4000)[:4000]
        verdict = paper.native_verdict(IDENTITY, ['Return for revision', 'writing', reason])
        proof = {'proof_summary': 'p' * 900, 'branch': 'work-' + 'b' * 110,
                 'head_sha': NEW_PROOF, 'lake_exit_code': 0, 'sorry_count': 0}
        decisions = accepted('lean', 'evolis_math_lean', {'deliverable': proof})
        decisions.append(dict(kind='checkout', task_name='review', action='revise', to='C', metadata=verdict))
        plan = dict(repository='owner/paper', lean_dir='.', tex_entry='main.tex',
                    roles={'writer': {'stage': 2, 'agent_id': uid(10)}})
        snapshot = {'run_id': '0' * 32, 'decisions': decisions}
        scope = dict(issue_id=IDENTITY['issue_id'], workspace_id=IDENTITY['workspace_id'],
                     project_id=None, workspace_slug='papers', connection='fixture')
        with (patch.object(roles, 'binding', return_value=scope),
              patch.object(roles, 'preflight', return_value=plan),
              patch.object(roles, '_context', return_value=(scope, ['multica', '--server-url',
                           'https://multica.example/service', 'issue', 'comment']))):
            envelope = workflow._handoff(snapshot, 'writer')
            self.assertEqual(json.loads(envelope), {'previous': proof, 'revision_reason': verdict['reason'],
                                                     'prior_pdf': IDENTITY})
            self.assertGreater(len(envelope), 4000)
            writer = roles._request('profile', snapshot, 'worktree', plan, 'writer', 2, envelope)
            self.assertIn('Handoff:', writer[6])
            self.assertIn('＠', writer[6])
            self.assertNotIn('@', writer[6])

    def test_writer_dispatch_result_is_accepted_only_with_current_lean_ancestry(self):
        # Pass through the Writer tool, using only provider response doubles.
        plan = dict(repository='owner/paper')
        completed = dict(child_issue_id=uid(11), agent_id=uid(12), role_run_id=uid(13))
        tool = 'evolis_math_writer'
        state = {'definition': {'id': 'math-paper'}, 'control': {'binding': {'binding_id': 'binding'},
                  'claims': {'writer': {'claim_id': 'claim'}}}, 'decisions': [
            *accepted('plan', paper.PLAN, plan),
            *accepted('lean', 'evolis_math_lean', {'deliverable': {'head_sha': 'c' * 40}}, call='old-lean'),
            dict(kind='checkout', task_name='review', action='revise', to='C',
                 metadata={'identity': IDENTITY, 'reason': 'Fix proof.'}),
            *accepted('lean', 'evolis_math_lean', {'deliverable': {'head_sha': NEW_PROOF}}, call='new-lean'),
            receipt('writer', tool, {'ready': False, 'role': 'writer', 'round_number': 2,
                                     'child_issue_id': completed['child_issue_id']}, call='dispatch')]}
        report = {'pr_number': 42, 'head_sha': OLD_HEAD}
        args = {'dispatch_call_id': 'dispatch', 'report_comment_id': uid(14)}
        comment = dict(id=uid(14), author_type='agent', author_id=uid(12), source_task_id=uid(13))
        side = {'repo': {'full_name': 'Owner/Paper'}}
        pr = {'number': 42, 'state': 'open', 'merged': False, 'base': side,
              'head': {**side, 'sha': OLD_HEAD, 'ref': 'work-writer'}}
        pair = {'name': 'Writer', 'email': '123+writer@users.noreply.github.com'}

        endpoint = f'repos/owner/paper/compare/{NEW_PROOF}...{OLD_HEAD}'
        with (patch.object(paper, 'configured_plan', return_value=plan),
              patch.object(workflow, '_context', return_value=(IDENTITY, ['cli'])),
              patch.object(workflow, 'verify_completed', return_value=completed),
              patch.object(workflow, 'github_origin', return_value=('https://github.com/Owner/Paper.git', 'Owner/Paper')),
              patch.object(workflow, 'require_github_origin'),
              patch.object(workflow.gh, '_ref', return_value='refs/heads/work-writer') as ref,
              patch.object(workflow.gh, '_remote', return_value=NEW_PROOF) as remote,
              patch.object(workflow, '_commit_identity', return_value=(pair, pair)),
              patch.object(workflow.gh, '_comments', return_value=[{**comment, 'content': json.dumps(report)}]),
              patch.object(workflow.gh, '_gh', side_effect=[pr]) as api):
            with self.assertRaisesRegex(WorkspaceError, 'live Writer PR source branch'):
                workflow.execute('profile', state, 'worktree', tool, args, Mock())
            api.assert_called_once_with('worktree', 'repos/owner/paper/pulls/42')
            ref.assert_called_once_with('worktree', 'work-writer')
            remote.assert_called_once_with('worktree', 'refs/heads/work-writer')
            remote.return_value = OLD_HEAD
            api.side_effect = [pr, {'status': 'diverged',
                                           'merge_base_commit': {'sha': 'c' * 40}}]
            with self.assertRaisesRegex(WorkspaceError, 'accepted Lean commit'):
                workflow.execute('profile', state, 'worktree', tool, args, Mock())
            api.assert_called_with('worktree', endpoint)
            api.side_effect = [pr, {'status': 'ahead', 'merge_base_commit': {'sha': NEW_PROOF}}]
            result = workflow.execute('profile', state, 'worktree', tool, args, Mock())
            self.assertIs(result['ready'], True)
            self.assertEqual(result['deliverable'], report)
