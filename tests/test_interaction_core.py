import unittest
import test_checkout as fixture


class InteractionTests(unittest.TestCase):
    setUp = fixture.CheckoutTests.setUp
    submit = fixture.CheckoutTests.submit
    read = fixture.CheckoutTests.read

    def test_writer_rejects_unbacked_transition(self):
        self.submit('claim')
        before = self.read()
        with self.assertRaisesRegex(ValueError, 'interaction'):
            self.binding.store.commit(self.run_id, expected_revision=before['revision'], task_states={'A': 'B'},
                                      decision={'kind': 'checkout', 'action': 'blocked'})
        self.assertEqual(self.read(), before)

    def test_no_checkout_block(self):
        self.submit('claim')
        for action, metadata in [('attempt', {'external_question': 'Why?'}), ('blocked', {'reason': 'Why?'})]:
            with self.assertRaisesRegex(ValueError, 'evolis_ask'):
                self.submit(action, metadata)
        self.assertEqual(self.read()['task_states']['A'], 'R')

    def begin(self, mode='question', **fields):
        from evolis.interaction import begin_interaction
        snap = self.read()
        return begin_interaction(self.binding.store, self.run_id, expected_revision=snap['revision'], task_name='A',
                                 claim_id=snap['control']['claims']['A']['claim_id'], call_id='ask', turn_id='turn',
                                 mode=mode, reason='Need input', **fields)

    def resolve(self, snap, source, answers):
        from evolis.interaction import resolve_interaction
        wait = snap['decisions'][-1]
        return resolve_interaction(self.binding.store, self.run_id, expected_revision=snap['revision'],
                                   interaction_id=wait['interaction_id'], claim_id=wait['claim_id'],
                                   source=source, answers=answers)

    def test_both_winner_orders_and_source_specific_wake(self):
        from evolis.interaction import StaleInteraction
        self.submit('claim')
        questions = [dict(question='Which?', kind='single_select', choices=['first']),
                     dict(question='Which others?', kind='multi_select', choices=['second']),
                     dict(question='Notes?', kind='text_input', required=False, multiline=True)]
        for first, second in [('hermes', 'evolis_dashboard'), ('evolis_dashboard', 'hermes')]:
            snap = self.begin(questions=questions)
            with self.assertRaises(ValueError):
                self.resolve(snap, first, ['first'])
            with self.assertRaises(ValueError):
                self.binding.store.unblock(self.run_id, 'A', expected_revision=snap['revision'])
            after = self.resolve(snap, first, ['other', ['second', 'third'], ''])
            rows = after['decisions'][snap['revision']:]
            result = rows[0]
            self.assertEqual(result['source'], first)
            self.assertEqual(result['interaction_result']['outcome'], 'submitted')
            self.assertEqual(result['interaction_result']['responses'][1]['user_response'], ['second', 'third'])
            self.assertEqual(result['interaction_result']['responses'][2], dict(
                question='Notes?', choices_offered=None, status='skipped', user_response=None))
            self.assertEqual([r['kind'] for r in rows[1:]], ['continuation_offer'] if first == 'evolis_dashboard' else [])
            with self.assertRaises(StaleInteraction):
                self.resolve(snap, second, ['wrong', [], ''])
            self.assertEqual(self.read(), after)

    def test_stalled_clear_and_answer_publish_together_for_both_sources(self):
        from unittest.mock import patch

        from evolis.core.continuation import pending_clarify_wake
        from evolis.core.continuation_alerts import stalled_event
        from evolis.core.query import Queries
        from evolis.core.run_events import read_observations
        from evolis.interaction import StaleInteraction

        self.submit('claim')
        store = self.binding.store
        queries = Queries(self.root)
        for source in ('evolis_dashboard', 'hermes'):
            before = self.read()
            scope = dict(task_name='A', claim_id=before['control']['claims']['A']['claim_id'],
                         binding_id=before['control']['binding']['binding_id'],
                         stop_revision=before['control'].get('stop_revision'))
            store.commit(self.run_id, expected_revision=before['revision'], task_states={},
                         decision=dict(scope, kind='stalled_alert', stalled_alert={'consecutive_idle_turns': 2}))
            pending = self.begin(questions=[dict(question='Which?', kind='text_input')])
            with patch('evolis.run_store._publish', side_effect=OSError('disk failure')):
                with self.assertRaises(OSError):
                    self.resolve(pending, source, ['private answer'])
            self.assertEqual(self.read(), pending)
            committed = self.resolve(pending, source, ['private answer'])
            self.assertEqual(self.read(), committed)
            result, linked = committed['decisions'][pending['revision']:]
            self.assertEqual(result['kind'], 'interaction_result')
            clear = stalled_event(result if source == 'evolis_dashboard' else linked)
            self.assertIsNotNone(clear)
            self.assertEqual(clear, dict(scope, kind='stalled_alert_cleared', source=source,
                                         observed_at=clear['observed_at']))
            if source == 'evolis_dashboard':
                self.assertEqual(pending_clarify_wake(committed, read_observations(store, committed)), linked)
            timeline = queries.events(self.run_id, 'A')['events']
            self.assertEqual(timeline[-1]['kind'], 'stalled_alert_cleared')
            self.assertNotIn('claim_id', timeline[-1]['decision'])
            self.assertNotIn('private answer', str(timeline))
            self.assertNotIn('stalled_alert', queries.run_show(self.run_id))
            with self.assertRaises(StaleInteraction):
                self.resolve(pending, source, ['second answer'])

    def test_secret_publication_rollback_and_losing_writer(self):
        import base64
        import os
        from unittest.mock import patch
        from evolis import env_secrets as vault
        from evolis.interaction import StaleInteraction
        self.submit('claim')
        snap = self.begin('env_secret', env_vars=[dict(name='GH_TOKEN')])
        with patch.object(vault, '_native_backend', return_value=None), patch.dict(
                os.environ, EVOLIS_SECRET_MASTER_KEY=base64.urlsafe_b64encode(os.urandom(32)).decode()):
            with patch('evolis.run_store._publish', side_effect=OSError('disk failure')):
                with self.assertRaises(vault.SecretError):
                    self.resolve(snap, 'evolis_dashboard', {'GH_TOKEN': 'first-canary'})
            self.assertEqual(self.read(), snap)
            with self.assertRaises(vault.SecretError):
                vault.select_secret(self.root, self.run_id, 'GH_TOKEN')
            after = self.resolve(snap, 'evolis_dashboard', {'GH_TOKEN': 'first-canary'})
            self.assertEqual(after['decisions'][-2]['interaction_result'], {'provided_keys': ['GH_TOKEN'], 'injected': True})
            with self.assertRaises(StaleInteraction):
                self.resolve(snap, 'hermes', {'GH_TOKEN': 'second-canary'})
            self.assertEqual(vault.select_secret(self.root, self.run_id, 'GH_TOKEN'), 'first-canary')
            self.assertFalse(any(b'canary' in p.read_bytes() for p in (self.root/'evolis').rglob('*') if p.is_file()))

    def test_simultaneous_sources_have_only_one_receipt(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from evolis.interaction import StaleInteraction
        self.submit('claim')
        snap = self.begin(questions=[dict(kind='text_input', question='Which?')])
        barrier = Barrier(2, timeout=5)

        def race(source):
            barrier.wait()
            try:
                self.resolve(snap, source, [source])
                return source
            except StaleInteraction:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            winner, = filter(None, pool.map(race, ['evolis_dashboard', 'hermes']))
        result, = (row for row in self.read()['decisions'] if row['kind'] == 'interaction_result')
        self.assertEqual(result['interaction_result']['responses'][0]['user_response'], winner)

    def test_protected_approval_exact_form_and_deadline_at_publication(self):
        import time
        from unittest.mock import patch
        from evolis import builtin_pipeline as pipeline, release_promotion as promotion
        from evolis.interaction import begin_interaction, resolve_interaction, StaleInteraction
        from test_pola98_blocked_revise import BlockedRevisionTests
        case = BlockedRevisionTests()
        self.addCleanup(case.doCleanups)
        task = promotion.STAGES[promotion.LAND]
        case.make_run(task, workflow=promotion.WORKFLOW)
        facts = dict(repository='org/repo', base_branch='develop', base_sha='a'*40, branch='candidate',
                     head_sha='b'*40, tree_sha='c'*40, pr_number=1)
        for source in ('hermes', 'evolis_dashboard'):
            snap = case.read()
            claim = snap['control']['claims'][task]
            with patch.object(time, 'time', return_value=1000):
                offer = promotion.approval(snap, 'merge', facts)
            # Use distinct candidate head for each approval.
            facts['head_sha'] = 'd'*40
            snap = case.append(dict(kind='task_tool_finished', task_name=task, **claim, call_id=source,
                                    tool_name=promotion.LAND, result=offer, status='ok'))
            wait = begin_interaction(case.binding.store, case.run_id, expected_revision=snap['revision'], task_name=task,
                                     claim_id=claim['claim_id'], turn_id='turn', call_id='call', mode='question',
                                     reason='Verify candidate', questions=[dict(kind='single_select', **offer['clarify']['questions'][0])])
            row = wait['decisions'][-1]
            self.assertFalse(row['interaction_spec']['questions'][0]['allow_other'])
            kwargs = dict(expected_revision=wait['revision'], claim_id=claim['claim_id'], source=source,
                          interaction_id=row['interaction_id'])
            with self.assertRaises(ValueError):
                resolve_interaction(case.binding.store, case.run_id, answers=['other'], **kwargs)
            deadline = offer['authorization']['expires']
            with patch.object(time, 'time', return_value=deadline), self.assertRaises(StaleInteraction):
                resolve_interaction(case.binding.store, case.run_id, answers=[pipeline.APPROVE], **kwargs)
            self.assertEqual(case.read(), wait)
            with patch.object(time, 'time', return_value=deadline - 1):
                after = resolve_interaction(case.binding.store, case.run_id, answers=[pipeline.APPROVE], **kwargs)
            result = after['decisions'][wait['revision']]
            self.assertEqual((result['development_approval'], result['approved_at']), (source, deadline - 1))

    def test_invalid_forms_leave_run_unchanged(self):
        self.submit('claim')
        before = self.read()
        for kwargs in [dict(questions=[]), dict(questions=[dict(kind='multi_select', question='?', choices=['a']*5)]),
                       dict(mode='env_secret', env_vars=[dict(name='PATH')]),
                       dict(mode='env_secret', env_vars=[dict(name='GH_TOKEN', value='do-not-store')])]:
            with self.assertRaises(ValueError):
                self.begin(**kwargs)
        self.assertEqual(self.read(), before)
