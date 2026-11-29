import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import evolis.multica_intake as multica_intake
from evolis.checkout import BUILTIN_ACCEPTANCE, Checkout
from evolis.query import Queries
from evolis.run_store import SUMMARY_LIMIT, RunConflictError
from evolis.session_binding import Caller, ControlDenied, SessionBinding
from evolis.workflow import CapabilityRegistry
import test_repository_registry as repositories


class RunSummaryTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / 'workflow').mkdir()
        (self.root / 'task').mkdir()
        (self.root / 'workflow/demo.yaml').write_text(
            'schema: evolis.workflow/v1\nid: demo\ntasks: [{id: first, uses: card, rely: []}]\n',
            encoding='utf-8')
        (self.root / 'task/card.yaml').write_text(
            'title: First\nguide: Do work\ntools: []\nacceptance: []\n', encoding='utf-8')
        self.binding = SessionBinding(self.root)
        self.registry = CapabilityRegistry({}, BUILTIN_ACCEPTANCE)
        self.actor = Caller('main', 'route')
        self.store = self.binding.store
        self.query = Queries(self.root)

    def run_tool(self, **args):
        return self.binding.run(self.actor, args, self.registry)

    def test_creation_is_optional_and_projected_from_committed_snapshots(self):
        legacy = self.store.create('demo', self.registry)
        new = self.run_tool(workflow_name='demo', summary='  Fix   résumé rendering  ')
        self.assertEqual(new['summary'], 'Fix résumé rendering')
        self.assertEqual(self.store.read(new['run_id'])['revision'], 0)
        (self.root / 'workflow/demo.yaml').unlink()
        (self.root / 'task/card.yaml').unlink()

        listing = self.query.run_list()
        self.assertEqual(listing['schema'], 'evolis.query.run_list/v1')
        rows = {row['run_id']: row for row in listing['runs']}
        self.assertEqual(rows[new['run_id']]['summary'], new['summary'])
        self.assertNotIn('summary', rows[legacy['run_id']])
        detail = self.query.run_show(new['run_id'])
        self.assertEqual(detail['schema'], 'evolis.query.run/v1')
        self.assertEqual(detail['summary'], new['summary'])
        self.assertNotIn('summary', self.query.run_show(legacy['run_id']))
        guide = self.binding.guide_context(self.actor)
        assert guide is not None
        self.assertNotIn('summary', json.loads(guide))

    def test_update_is_atomic_metadata_only_and_idempotent(self):
        run_id = self.run_tool(workflow_name='demo')['run_id']
        Checkout(self.binding, BUILTIN_ACCEPTANCE).submit(self.actor, 'first', 'claim')
        before = self.store.read(run_id)
        with patch('evolis.run_store._publish', side_effect=OSError('failed publication')):
            with self.assertRaises(OSError):
                self.run_tool(run_id=run_id, summary='Not published')
        self.assertEqual(self.store.read(run_id), before)

        response = self.run_tool(run_id=run_id, summary='Renamed')
        self.assertEqual(response, {'run_id': run_id, 'summary': 'Renamed', 'revision': before['revision'] + 1})
        self.assertEqual(self.store.read(run_id), {
            **before, 'summary': 'Renamed', 'revision': response['revision'],
            'decisions': [*before['decisions'], {'kind': 'run_summary_updated'}],
        })
        self.assertEqual(self.run_tool(run_id=run_id, summary=' Renamed '), response)
        with self.assertRaises(RunConflictError):
            self.store.commit(run_id, expected_revision=before['revision'], task_states={},
                              decision={'kind': 'run_summary_updated'}, summary='Conflicting rename')
        self.assertEqual(self.query.run_show(run_id)['summary'], 'Renamed')
        self.assertEqual(self.query.run_list()['runs'][0]['summary'], 'Renamed')
        guide = self.binding.guide_context(self.actor)
        assert guide is not None
        self.assertNotIn('summary', json.loads(guide))
        self.assertEqual(self.run_tool(run_id=run_id)['state'], 'R')
        self.assertEqual(self.store.read(run_id)['revision'], response['revision'])

    def test_rename_does_not_reconnect_take_over_or_create(self):
        run_id = self.run_tool(workflow_name='demo')['run_id']
        another = self.store.create('demo', self.registry)['run_id']
        before = list(self.store.list_runs())
        for caller, target in ((Caller('other', 'route'), run_id),
                               (Caller('main', 'different-route'), run_id), (self.actor, another)):
            with self.subTest(caller=caller, target=target), self.assertRaises(ControlDenied):
                self.binding.run(caller, {'run_id': target, 'summary': 'Denied'}, self.registry)
        with self.assertRaises(ValueError):
            self.run_tool(summary='No target')
        with self.assertRaises(ValueError):
            self.run_tool(run_id=run_id, summary='Not a repository change', repository='Org/repo')
        self.assertEqual(list(self.store.list_runs()), before)

    def test_invalid_explicit_summaries_do_not_publish(self):
        for invalid in ('', ' \t\n ', 'x' * (SUMMARY_LIMIT + 1), 'hello\x00world', '\ud800', None):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, 'Summary must'):
                self.run_tool(workflow_name='demo', summary=invalid)
        self.assertEqual(list(self.store.list_runs()), [])

    def test_cannot_rename_stopped_ended_or_terminal_run(self):
        for phase in ('stopped', 'ended', 'completed', 'failed'):
            with self.subTest(phase=phase):
                run_id = self.run_tool(workflow_name='demo', summary='Original')['run_id']
                if phase == 'stopped':
                    self.store.set_execution(run_id, allowed=False)
                elif phase == 'ended':
                    self.binding.finalize_session(self.actor.session_id)
                else:
                    self.store.commit(run_id, expected_revision=0,
                                      task_states={'first': 'S' if phase == 'completed' else 'F'},
                                      decision={'kind': 'fixture'})
                before = self.store.read(run_id)
                with self.assertRaises(ControlDenied):
                    self.run_tool(run_id=run_id, summary='Changed')
                self.assertEqual(self.store.read(run_id), before)
                if phase == 'ended':
                    self.run_tool(run_id=run_id)
                self.binding.logout(self.actor)

    def test_successful_intake_fills_only_missing_summary(self):
        (self.root / 'workflow/demo.yaml').write_text(
            'schema: evolis.workflow/v1\nid: demo\ntasks: [{id: intake, uses: card, rely: []}]\n',
            encoding='utf-8')
        checkout = Checkout(self.binding, BUILTIN_ACCEPTANCE)
        for args, expected in (({}, 'A clear summary'), ({'summary': 'Explicit'}, 'Explicit')):
            run_id = self.run_tool(workflow_name='demo', **args)['run_id']
            self.assertTrue(checkout.submit(self.actor, 'intake', 'claim')['accepted'])
            result = checkout.submit(self.actor, 'intake', 'success',
                                     metadata={'work_content': '\n A clear summary \nMore detail'})
            self.assertTrue(result['accepted'], result)
            self.assertEqual(self.query.run_show(run_id)['summary'], expected)
            self.binding.logout(self.actor)


class RunSummaryIntakeTests(unittest.TestCase):
    def setUp(self):
        self.host = repositories.RepositoryRegistryTests()
        self.addCleanup(self.host.doCleanups)
        self.host.setUp()

    def test_issue_default_uses_existing_verified_lookup_and_only_display_metadata(self):
        self.host.start_host(default=self.host.COMPANY)
        self.host.observe(f'Start {self.host.NUMBER}\nNot the summary')
        original_issue = multica_intake._issue

        def titled(*args, **kwargs):
            row = original_issue(*args, **kwargs)
            assert row is not None
            return {**row, 'title': '  Math\n workflow  ', 'description': 'x' * 25000}

        with patch.object(multica_intake, '_issue', side_effect=titled):
            result = self.host.tool(issue_url=self.host.NUMBER)
        self.host.assert_started(result, self.host.COMPANY)
        self.assertEqual(result['summary'], f'{self.host.NUMBER}: Math workflow')
        self.assertEqual(sum(call[7:9] == ['issue', 'get'] for call in self.host.calls), 1)
        snapshot = Queries(self.host.profile).run_snapshot(result['run_id'])
        self.assertNotIn('title', snapshot['execution_scope']['issue'])
        self.assertNotIn('title', snapshot['control']['development_issue'])
        self.assertEqual(snapshot['summary'], result['summary'])

    def test_explicit_summary_overrides_title_and_tool_can_rename(self):
        self.host.start_host(default=self.host.COMPANY)
        self.host.observe(f'Start {self.host.NUMBER}')
        result = self.host.tool(issue_url=self.host.NUMBER, summary='Explicit one')
        self.host.assert_started(result, self.host.COMPANY)
        self.assertEqual(result['summary'], 'Explicit one')
        self.assertEqual(self.host.tool(run_id=result['run_id'], summary='New wording'),
                         {'run_id': result['run_id'], 'revision': 1, 'summary': 'New wording'})

    def test_direct_created_run_does_not_copy_raw_chat_into_summary(self):
        self.host.start_host(default=self.host.COMPANY)
        payload = '  Audit   local results  \nDo not persist second line'
        self.host.observe(payload)
        result = self.host.tool(workflow_name='verify-only', repository=self.host.COMPANY)
        self.assertIn('run_id', result, result)
        self.assertNotIn('summary', result)

    def test_missing_issue_title_leaves_summary_for_intake(self):
        self.host.start_host()
        self.host.observe(f'Start {self.host.NUMBER}.\nSecond line')
        original_issue = multica_intake._issue

        def untitled(*args, **kwargs):
            row = original_issue(*args, **kwargs)
            assert row is not None
            return {**row, 'title': '   '}

        with patch.object(multica_intake, '_issue', side_effect=untitled):
            result = self.host.tool(issue_url=self.host.NUMBER)
            self.assertIn('repositories', result, result)
            self.host.signal('post_llm_call', turn_id=self.host.turn)
            self.host.observe(self.host.EVOLIS, turn='select')
            result = self.host.tool(issue_url=self.host.NUMBER, repository=self.host.EVOLIS)
        self.host.assert_started(result, self.host.EVOLIS)
        self.assertNotIn('summary', result)


if __name__ == '__main__':
    unittest.main()
