"""Interactive entry through the registered tools, with isolated Git and Multica fixtures."""

import unittest
from importlib.resources import files
from typing import Any
from unittest.mock import patch

import test_repository_registry as registry
from test_await_tool import Lifecycle
from test_guides import Host

from evolis._plugin.issue_carryover import IssueIntent
from evolis.connectors.multica.multica_intake import BIND
from evolis.core.run_store import RunStore
from evolis.workflows.development.builtin_pipeline import LAND, REVIEW

PROMOTION = 'evolis-release-promote'


class IssueCarryoverTests(unittest.TestCase):
    def setUp(self):
        host = registry.RepositoryRegistryTests()
        self.addCleanup(host.doCleanups)
        host.setUp()
        interactive = Host()
        interactive.subagent_lifecycle = Lifecycle()
        with patch.object(registry, 'Host', return_value=interactive):
            host.start_host(default=host.EVOLIS)
        host.register(host.second_entry)
        for kind in ('workflow', 'task'):
            for asset in files('evolis.assets').joinpath(kind + 's').iterdir():
                if asset.name.endswith('.yaml'):
                    (host.profile / kind / asset.name).write_bytes(asset.read_bytes())
        self.host = host
        self.store = RunStore(host.profile)

    def development(self, *, verified=True, complete=True):
        host = self.host
        host.observe(host.NUMBER, turn=f'dev-{len(list(self.store.list_runs()))}')
        started = host.tool(issue_url=host.NUMBER)
        self.assertEqual(started.get('workflow_name'), 'evolis-development', started)
        run = self.store.read(started['run_id'])
        issue = run['execution_scope']['issue']
        if verified:
            run = self.store.commit(run['run_id'], expected_revision=run['revision'], task_states={}, decision={
                'kind': 'task_tool_finished', 'tool_name': BIND, 'status': 'ok', 'multica_binding': issue,
            })
        if complete:
            run = self.store.commit(run['run_id'], expected_revision=run['revision'], task_states={}, decision={
                'kind': 'task_tool_finished', 'tool_name': REVIEW, 'status': 'ok',
                'result': {'state': 'draft_published', 'policy': {'base_branch': 'release-test'}},
            })
            self.store.commit(run['run_id'], expected_revision=run['revision'],
                              task_states=dict.fromkeys(run['task_states'], 'S'), decision={
                                  'kind': 'task_tool_finished', 'tool_name': LAND, 'call_id': 'land', 'status': 'ok',
                                  'result': {'ready': True, 'merge_sha': host.second_head,
                                             'policy': {'repository': host.EVOLIS, 'base_branch': 'release-test'}},
                              }, followup={'kind': 'checkout', 'task_name': 'landing', 'to': 'S', 'action': 'success',
                                           'metadata': {'call_id': 'land'}})
        return run['run_id']

    def assert_promoted(self, source, **args):
        host = self.host
        result = host.tool(workflow_name=PROMOTION, **args)
        self.assertEqual(result.get('carryover'), f'已承接同会话上游工单 {host.NUMBER}（来源 Run {source}）', result)
        self.assertNotIn('clarify', result)
        self.assertFalse(any('search' in call for call in host.calls))
        self.assertEqual(result['task_name'], 'prepare-promote')
        self.assertEqual(result['state'], 'P')
        run = self.store.read(result['run_id'])
        self.assertEqual(run['execution_scope']['promotion_source_run'], source)
        self.assertEqual(run['execution_scope']['issue']['issue_id'], host.I1)
        self.assertEqual(run['execution_scope']['repository'], host.EVOLIS)
        self.assertNotIn('human_issue_entry', run['control'])
        self.assertEqual(run['control']['claims'], {})
        self.assertIn('error', host.tool(workflow_name=PROMOTION))

    def test_logout_during_promotion_turn(self):
        source = self.development()
        self.host.observe('发布 develop', turn='publish')
        self.assertIn('error', self.host.tool(workflow_name=PROMOTION))
        self.assertTrue(self.host.tool('evolis_logout')['unbound'])
        self.assert_promoted(source)

    def test_previous_turn_logout_and_matching_explicit_argument(self):
        source = self.development()
        self.host.tool('evolis_logout')
        self.host.observe('请晋级到 main。', turn='publish')
        self.assert_promoted(source, issue_url=self.host.NUMBER)

    def test_absent_binding_or_unfinished_run(self):
        for verified, complete in ((False, True), (True, False)):
            self.development(verified=verified, complete=complete)
            self.host.tool('evolis_logout')
            self.host.observe('发布 develop', turn=f'publish-{verified}')
            self.assertIn('error', self.host.tool(workflow_name=PROMOTION))

    def test_ambiguous_delivery_requires_normal_disambiguation(self):
        self.development()
        self.host.tool('evolis_logout')
        source = self.development()
        self.host.tool('evolis_logout')
        self.host.observe('发布 develop', turn='publish')
        self.assertIn('No unique completed', self.host.tool(workflow_name=PROMOTION)['error'])
        self.assertIn('error', self.host.tool(workflow_name=PROMOTION, source_run_id=source))
        self.host.observe(f'发布 develop {self.host.NUMBER} {source}', turn='explicit')
        result = self.host.tool(workflow_name=PROMOTION, issue_url=self.host.NUMBER, source_run_id=source)
        self.assertIn('run_id', result, result)
        self.assertNotIn('carryover', result)

    def test_interactive_provenance_and_route(self):
        host = self.host
        self.development()
        host.tool('evolis_logout')
        cases: tuple[dict[str, Any], ...] = (
            {'viewer': False}, {'unattended': True}, {'finite': True}, {'role': 'tool'},
            {'content': 'other'}, {'parent': 'parent'}, {'display_kind': 'injected'},
        )
        for index, facts in enumerate(cases):
            host.observe('发布 develop', turn=f'auto-{index}', **facts)
            self.assertIn('error', host.tool(workflow_name=PROMOTION))
        host.session = 'another'
        host.observe('发布 develop', turn='other')
        self.assertIn('error', host.tool(workflow_name=PROMOTION))
        host.session, host.route = 'main', 'other-route'
        host.observe('发布 develop', turn='different-route')
        self.assertIn('error', host.tool(workflow_name=PROMOTION))

    def test_no_ticket_reuse_after_intervening_issue(self):
        self.development()
        self.host.tool('evolis_logout')
        self.host.observe('发布 develop POLA-999', turn='conflict')
        self.assertIn('error', self.host.tool(workflow_name=PROMOTION, issue_url=self.host.NUMBER))
        self.host.observe('发布 develop', turn='later')
        self.assertIn('error', self.host.tool(workflow_name=PROMOTION))

    def test_finished_turn_and_replayed_submission_are_not_authority(self):
        host = self.host
        self.development()
        host.tool('evolis_logout')
        host.observe('发布 develop', turn='publish')
        host.signal('post_llm_call', turn_id=host.turn)
        self.assertIn('error', host.tool(workflow_name=PROMOTION))
        host.observe('发布 develop', turn='replay', submission='publish')
        self.assertIn('error', host.tool(workflow_name=PROMOTION))

    def test_search_cannot_fall_back_to_carryover(self):
        host = self.host
        self.development()
        host.tool('evolis_logout')
        host.observe('发布 develop', turn='publish')
        self.assertIn('candidates', host.tool('evolis_issue_search', query='Math workflow'))
        self.assertIn('error', host.tool(workflow_name=PROMOTION))

    def test_reject_overrides_and_live_issue_drift(self):
        host = self.host
        source = self.development()
        host.tool('evolis_logout')
        host.observe('发布 develop', turn='publish')
        overrides: tuple[dict[str, Any], ...] = (
            {'issue_url': 'POLA-999'}, {'repository': host.COMPANY}, {'source_run_id': source},
            {'release_branch': 'release-20261128000000-123'}, {'review_only': True}, {'run_id': source},
        )
        for args in overrides:
            self.assertIn('error', host.tool(workflow_name=PROMOTION, **args))
        self.assertIn('error', host.tool(issue_url=host.NUMBER))
        host.live_id = host.I2
        self.assertIn('error', host.tool(workflow_name=PROMOTION))
        self.assertEqual([r['run_id'] for r in self.store.list_runs()], [source])

    def test_changed_logout_revision(self):
        source = self.development()
        self.host.tool('evolis_logout')
        self.host.observe('发布 develop', turn='publish')
        self.store.commit(source, expected_revision=self.store.read(source)['revision'], task_states={},
                          decision={'kind': 'audit'})
        self.assertIn('changed', self.host.tool(workflow_name=PROMOTION)['error'])

    def test_only_whole_commands_consult_session_state(self):
        for text in ('不要发布 develop', '发布 develop？', '`发布 develop`', '发布 develop POLA-9',
                     '发布 main https://multica.example/team/issues/POLA-9', '发布 main\n> POLA-9', '继续'):
            with self.subTest(text=text):
                self.assertIsNone(IssueIntent.capture(text, None, None, 'turn', None).run_id)
