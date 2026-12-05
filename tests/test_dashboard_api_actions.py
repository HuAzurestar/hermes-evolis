import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import test_dashboard_runs as dashboard
import test_interaction_recovery as recovery

from evolis.contracts.dashboard import ApprovalAnswer, InputAnswer, RestartRequest
from evolis.core.checkout import Checkout
from evolis.core.interaction import StaleInteraction, begin_interaction
from evolis.core.session_binding import SessionBinding
from evolis.surfaces.dashboard.dashboard_clarify import StaleClarify
from evolis.surfaces.dashboard.dashboard_interaction import submit_interaction
from evolis.surfaces.dashboard.dashboard_runs import RunViews
from evolis.surfaces.dashboard_api.actions import RestartInProgress, RestartUnavailable, answer, restart
from evolis.workflows.development.builtin_pipeline import APPROVE, DECLINE
from evolis.workflows.release_promote.release_promotion import APPROVE_PUBLISH, DECLINE_PUBLISH


class InputActionTests(unittest.TestCase):
    root: Path
    checkout: Checkout
    binding: SessionBinding
    setUp = dashboard.DashboardRunTests.setUp
    create = dashboard.DashboardRunTests.create

    def open_wait(self, **spec):
        actor, run = self.create(1)
        self.checkout.submit(actor, 'A', 'claim')
        store = self.binding.store
        snapshot = store.read(run)
        claim_id = snapshot['control']['claims']['A']['claim_id']
        waiting = begin_interaction(store, run, expected_revision=snapshot['revision'], task_name='A',
                                    claim_id=claim_id, turn_id='turn', call_id='call', reason='Test input', **spec)
        return RunViews(self.root), run, waiting, waiting['decisions'][-1]['interaction_id'], claim_id

    def test_exact_input_commits_once_and_retains_legacy_wake(self):
        views, run, waiting, iid, claim = self.open_wait(mode='question', questions=[
            dict(question='Target?', kind='single_select', choices=['default'], allow_other=False),
            dict(question='Options?', kind='multi_select', choices=['one', 'two']),
            dict(question='Notes?', kind='text_input', required=False),
        ])
        store = views.queries.store
        base = dict(kind='input', expected_revision=waiting['revision'], claim_id=claim)
        supplied = {'0': ['default'], '1': ['one', 'custom']}
        for invalid in ({'1': ['one']}, {**supplied, '3': ['unknown']}, {**supplied, '0': ['disallowed']},
                        {**supplied, '1': ['other', 'custom']}, {**supplied, '1': ['one', 'one']},
                        {**supplied, '2': []}, {**supplied, '2': ['a', 'b']}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                answer(views, run, iid, InputAnswer.model_validate(dict(base, answers=invalid)))
        payload = InputAnswer.model_validate(dict(base, answers=supplied))
        for wrong_id, wrong_payload in ((iid + 'x', payload), (iid, payload.model_copy(update={'claim_id': 'wrong'})),
                                        (iid, payload.model_copy(update={'expected_revision': 0})),
                                        (iid, ApprovalAnswer(kind='approval', expected_revision=waiting['revision'],
                                                             claim_id=claim, decision='approve'))):
            with self.assertRaises(StaleInteraction):
                answer(views, run, wrong_id, wrong_payload)
        self.assertEqual(store.read(run), waiting)
        with self.assertRaises(FileNotFoundError):
            answer(RunViews(self.root / 'other'), run, iid, payload)

        receipt = answer(views, run, iid, payload)
        committed = store.read(run)
        self.assertEqual(receipt.model_dump(), dict(run_id=run, revision=committed['revision'], interaction_id=iid))
        result, wake = committed['decisions'][len(waiting['decisions']):]
        self.assertEqual(committed['task_states']['A'], 'R')
        self.assertEqual(result['source'], 'evolis_dashboard')
        self.assertEqual(wake['kind'], 'continuation_offer')
        responses = result['interaction_result']['responses']
        self.assertEqual([r['user_response'] for r in responses], ['default', ['one', 'custom'], None])
        self.assertEqual(responses[2]['status'], 'skipped')
        for revision in (waiting['revision'], committed['revision']):
            with self.assertRaises(StaleInteraction):
                answer(views, run, iid, payload.model_copy(update={'expected_revision': revision}))
        legacy = dict(run_id=[run], revision=[str(waiting['revision'])], claim_id=[claim],
                      interaction_id=[iid], answer_0=['default'], answer_1=['two'])
        with self.assertRaises(StaleClarify):
            submit_interaction(store, run, legacy)
        self.assertEqual(store.read(run), committed)

    def test_legacy_form_wins_when_it_commits_between_api_read_and_write(self):
        views, run, waiting, iid, claim = self.open_wait(mode='question', questions=[
            dict(question='Notes?', kind='text_input'),
        ])
        store = views.queries.store
        payload = InputAnswer(kind='input', expected_revision=waiting['revision'], claim_id=claim,
                              answers={'0': ['API answer']})
        legacy = dict(run_id=[run], revision=[str(waiting['revision'])], claim_id=[claim],
                      interaction_id=[iid], answer_0=['Form answer'])
        commit = store.commit

        def commit_after_form(*args, **kwargs):
            with patch.object(store, 'commit', commit):
                submit_interaction(store, run, legacy)
            return commit(*args, **kwargs)

        with patch.object(store, 'commit', side_effect=commit_after_form), self.assertRaises(StaleInteraction):
            answer(views, run, iid, payload)
        result, wake = store.read(run)['decisions'][len(waiting['decisions']):]
        self.assertEqual(result['interaction_result']['responses'][0]['user_response'], 'Form answer')
        self.assertEqual(wake['kind'], 'continuation_offer')

    def test_secret_entry_has_no_json_answer_path(self):
        views, run, waiting, iid, claim = self.open_wait(mode='env_secret', env_vars=[dict(name='API_KEY')])
        payload = InputAnswer(kind='input', expected_revision=waiting['revision'], claim_id=claim,
                              answers={'0': ['not-for-storage']})
        with self.assertRaises(FileNotFoundError):
            answer(views, run, iid, payload)
        self.assertEqual(views.queries.store.read(run), waiting)


class ApprovalActionTests(unittest.TestCase):
    protected_wait = recovery.RecoveryTests.protected_wait

    def test_decisions_map_to_exact_offer_and_expiry_is_rechecked_at_commit(self):
        cases = (('publish', 'approve', APPROVE_PUBLISH), ('publish', 'decline', DECLINE_PUBLISH),
                 ('merge', 'approve', APPROVE), ('merge', 'decline', DECLINE))
        for action, verdict, choice in cases:
            with self.subTest(action=action, verdict=verdict):
                case, _, offer, _, waiting = self.protected_wait(action)
                run, wait = case.run_id, waiting['decisions'][-1]
                views = RunViews(case.binding.profile_root)
                store = views.queries.store
                iid = wait['interaction_id']
                deadline = offer['authorization']['expires']
                payload = ApprovalAnswer.model_validate(dict(kind='approval', expected_revision=waiting['revision'],
                                                            claim_id=wait['claim_id'], decision=verdict))
                with patch('evolis.core.interaction.time.time', return_value=deadline - 1):
                    input_payload = InputAnswer(kind='input', expected_revision=payload.expected_revision,
                                                claim_id=payload.claim_id, answers={'0': [choice]})
                    with self.assertRaises(StaleInteraction):
                        answer(views, run, iid, input_payload)
                commit = store.commit

                def expired_commit(*args, deadline=deadline, commit=commit, **kwargs):
                    with patch('evolis.core.interaction.time.time', return_value=deadline):
                        return commit(*args, **kwargs)

                with (patch('evolis.core.interaction.time.time', return_value=deadline - 1),
                      patch.object(store, 'commit', side_effect=expired_commit), self.assertRaises(StaleInteraction)):
                    answer(views, run, iid, payload)
                self.assertEqual(case.read(), waiting)
                with patch('evolis.core.interaction.time.time', return_value=deadline - 1):
                    receipt = answer(views, run, iid, payload)
                committed = case.read()
                self.assertEqual(receipt.revision, committed['revision'])
                result = committed['decisions'][len(waiting['decisions'])]
                field = 'development_approval' if verdict == 'approve' else 'development_declined'
                self.assertEqual(result[field], wait['development_approval_call'])
                self.assertEqual(result['interaction_result']['responses'][0]['user_response'], choice)
                self.assertEqual('approved_at' in result, verdict == 'approve')


class RestartActionTests(unittest.TestCase):
    root: Path
    setUp = dashboard.DashboardRunTests.setUp

    def test_no_supervisor_is_unavailable_and_trusted_supervisor_is_profile_scoped(self):
        views = RunViews(self.root)
        payload = RestartRequest(component='daemon')
        with self.assertRaises(RestartUnavailable):
            restart(views, payload)
        supervisor = Mock()
        with patch.object(views, 'restart_supervisor', supervisor, create=True):
            self.assertEqual(restart(views, payload).model_dump(), dict(component='daemon', status='accepted'))
            supervisor.assert_called_once_with(self.root.resolve())
            for error, expected in ((RestartInProgress('busy'), RestartInProgress),
                                    (OSError('unreachable'), RestartUnavailable)):
                supervisor.reset_mock(side_effect=True)
                supervisor.side_effect = error
                with self.assertRaises(expected):
                    restart(views, payload)
                supervisor.assert_called_once_with(self.root.resolve())
