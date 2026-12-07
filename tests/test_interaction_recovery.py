import os
import re
import unittest
from contextlib import closing
from http.client import HTTPConnection
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit

from evolis import release_promotion as promotion
from evolis.builtin_pipeline import APPROVE, DECLINE
from evolis.interaction import StaleInteraction, begin_interaction, recover_expired_approval, resolve_interaction
import test_dashboard_runs as dashboard
import test_interaction_core as core
import test_pola98_blocked_revise as fixtures


class RecoveryTests(unittest.TestCase):
    def protected_wait(self, action='merge', *, issued_at=1000):
        case = fixtures.BlockedRevisionTests()
        self.addCleanup(case.doCleanups)
        tool = promotion.LAND if action == 'merge' else promotion.VERIFY
        task = promotion.STAGES[tool]
        case.make_run(task, workflow=promotion.WORKFLOW)
        facts = dict(repository='org/repo', base_branch='develop', base_sha='a'*40, branch='candidate',
                     head_sha='b'*40, tree_sha='c'*40, pr_number=1)
        with patch('evolis.release_promotion.time.time', return_value=issued_at):
            offer = promotion.approval(case.read(), action, facts)
        claim = case.read()['control']['claims'][task]
        prepared = case.append(dict(kind='task_tool_finished', task_name=task, **claim, call_id='protected-offer',
                                    tool_name=tool, result=offer, status='ok'))
        args = dict(task_name=task, claim_id=claim['claim_id'], turn_id='turn', call_id='form', mode='question',
                    reason='Verify candidate', questions=[dict(kind='single_select', **offer['clarify']['questions'][0])])
        wait = begin_interaction(case.binding.store, case.run_id, expected_revision=prepared['revision'], **args)
        return case, facts, offer, args, wait

    def test_recovery_preserves_claim_and_requires_fresh_protected_offer(self):
        for action in ('publish', 'merge'):
            with self.subTest(action=action):
                case, facts, offer, args, wait = self.protected_wait(action)
                store, run = case.binding.store, case.run_id
                row = wait['decisions'][-1]
                deadline = offer['authorization']['expires']
                identity = dict(claim_id=row['claim_id'], interaction_id=row['interaction_id'])
                with patch('evolis.interaction.time.time', return_value=deadline - 1), self.assertRaises(StaleInteraction):
                    recover_expired_approval(store, run, expected_revision=wait['revision'], **identity)
                self.assertEqual(case.read(), wait)
                with patch('evolis.interaction.time.time', return_value=deadline):
                    with self.assertRaises(StaleInteraction):
                        recover_expired_approval(store, run, expected_revision=wait['revision'],
                                                 **{**identity, 'claim_id': 'another-claim'})
                    after = recover_expired_approval(store, run, expected_revision=wait['revision'], **identity)
                self.assertEqual(after['control'], wait['control'])
                self.assertEqual(after['task_states'], {**wait['task_states'], row['task_name']: 'R'})
                self.assertEqual(after['decisions'][:-1], wait['decisions'])
                recovery = after['decisions'][-1]
                self.assertEqual((recovery['kind'], recovery['interaction_id'], recovery['expired_offer_call_id']),
                                 ('interaction_expired_recovered', row['interaction_id'], 'protected-offer'))
                self.assertTrue({'development_approval', 'development_declined', 'approved_at',
                                 'interaction_result'}.isdisjoint(recovery))
                for revision in (wait['revision'], after['revision']):
                    with self.assertRaises(StaleInteraction):
                        recover_expired_approval(store, run, expected_revision=revision, **identity)
                    for source in ('hermes', 'evolis_dashboard'):
                        with self.assertRaises(StaleInteraction):
                            resolve_interaction(store, run, expected_revision=revision, source=source, **identity,
                                                answers=[offer['clarify']['questions'][0]['choices'][0]])
                with self.assertRaises(StaleInteraction):
                    begin_interaction(store, run, expected_revision=after['revision'], **args)
                # Clock rollback must not make the retired offer usable again.
                with patch('evolis.release_promotion.time.time', return_value=deadline - 10):
                    fresh = promotion.approval(after, action, facts)
                    self.assertNotEqual(fresh['authorization']['expires'], deadline)
                    self.assertEqual(fresh['authorization']['scope'], offer['authorization']['scope'])
                    prepared = case.append({**wait['decisions'][-2], 'call_id': 'fresh-offer', 'result': fresh})
                    args['questions'] = [dict(kind='single_select', **fresh['clarify']['questions'][0])]
                    reopened = begin_interaction(store, run, expected_revision=prepared['revision'], **args)
                    fresh_wait = reopened['decisions'][-1]
                    self.assertNotEqual(fresh_wait['interaction_id'], row['interaction_id'])
                    self.assertEqual(fresh_wait['development_approval_call'], 'fresh-offer')
                    self.assertEqual(promotion.approval(reopened, action, facts), fresh)

    def test_recovery_rejects_superseded_stopped_and_answered_waits(self):
        for variant in ('superseded', 'stopped', 'answered', 'declined'):
            with self.subTest(variant=variant):
                case, _, offer, args, wait = self.protected_wait()
                store, run = case.binding.store, case.run_id
                row = wait['decisions'][-1]
                deadline = offer['authorization']['expires']
                identity = dict(claim_id=row['claim_id'], interaction_id=row['interaction_id'])
                if variant == 'superseded':
                    current = case.append({**wait['decisions'][-2], 'call_id': 'replacement'})
                elif variant == 'stopped':
                    current = case.append({'kind': 'test_stop'}, control={**wait['control'], 'execution_allowed': False})
                else:
                    choice = APPROVE if variant == 'answered' else DECLINE
                    with patch('evolis.interaction.time.time', return_value=deadline - 1):
                        answered = resolve_interaction(store, run, expected_revision=wait['revision'], source='hermes',
                                                       answers=[choice], **identity)
                    # Even a re-presentation of the same offer is not an unanswered offer.
                    current = begin_interaction(store, run, expected_revision=answered['revision'], **args)
                    identity['interaction_id'] = current['decisions'][-1]['interaction_id']
                with patch('evolis.interaction.time.time', return_value=deadline), self.assertRaises(StaleInteraction):
                    recover_expired_approval(store, run, expected_revision=current['revision'], **identity)
                self.assertEqual(case.read(), current)

    def test_recovery_cas_loses_to_an_answer_committed_before_expiry(self):
        case, _, offer, _, wait = self.protected_wait()
        store, row = case.binding.store, wait['decisions'][-1]
        deadline = offer['authorization']['expires']
        identity = dict(claim_id=row['claim_id'], interaction_id=row['interaction_id'])
        commit = store.commit

        def commit_after_concurrent_answer(*args, **kwargs):
            with patch.object(store, 'commit', commit), patch('evolis.interaction.time.time', return_value=deadline - 1):
                resolve_interaction(store, case.run_id, expected_revision=wait['revision'], source='hermes',
                                    answers=[APPROVE], **identity)
            return commit(*args, **kwargs)

        with patch.object(store, 'commit', side_effect=commit_after_concurrent_answer), self.assertRaises(StaleInteraction):
            recover_expired_approval(store, case.run_id, expected_revision=wait['revision'], **identity)
        appended, = case.read()['decisions'][len(wait['decisions']):]
        self.assertEqual(appended['development_approval'], 'protected-offer')
        self.assertEqual(appended['approved_at'], deadline - 1)

    def test_authenticated_dashboard_recovery_post(self):
        case, _, offer, _, wait = self.protected_wait()
        run, row = case.run_id, wait['decisions'][-1]
        deadline = offer['authorization']['expires']
        path = f'/p/default/runs/{run}'
        origin = 'http://127.0.0.1:8765'
        token = 'operator-' + 'a' * 32
        headers = {'X-Evolis-Operator-Proxy': token, 'Origin': origin, 'Sec-Fetch-Site': 'same-origin',
                   'Sec-Fetch-Mode': 'navigate', 'Sec-Fetch-User': '?1',
                   'Content-Type': 'application/x-www-form-urlencoded'}
        with patch.dict(os.environ, EVOLIS_DASHBOARD_ACTION_ORIGIN=origin,
                        EVOLIS_DASHBOARD_OPERATOR_PROXY_TOKEN=token), dashboard.serving(data_root=case.binding.profile_root) as url:
            def request(method, target, hdr, fields=None):
                with closing(HTTPConnection(urlsplit(url).netloc, timeout=5)) as conn:
                    conn.request(method, target, headers=hdr, body=None if fields is None else urlencode(fields, doseq=True))
                    response = conn.getresponse()
                    return response.status, response.read().decode()

            with patch('evolis.interaction.time.time', return_value=deadline - 1):
                self.assertNotIn('/interaction-recover', request('GET', path, headers)[1])
            with patch('evolis.interaction.time.time', return_value=deadline):
                self.assertNotIn('/interaction-recover', request('GET', path, {})[1])
                status, html = request('GET', path, headers)
                self.assertEqual(status, 200)
                form = re.search(rf'<form[^>]*action="{run}/interaction-recover"[^>]*>(.*?)</form>', html, re.S)
                assert form is not None
                self.assertNotIn('name="answer_', html)
                fields = dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)">', form[1]))
                for hdr, changes, expected in (
                        ({**headers, 'X-Evolis-Operator-Proxy': ''}, {}, 403),
                        ({**headers, 'Origin': 'https://elsewhere.test'}, {}, 403),
                        (headers, {'csrf': 'invalid'}, 403), (headers, {'revision': '0'}, 409),
                        (headers, {'interaction_id': 'different'}, 409), (headers, {'claim_id': 'other'}, 409),
                        (headers, {'answer_0': offer['clarify']['questions'][0]['choices'][0]}, 409)):
                    self.assertEqual(request('POST', path + '/interaction-recover', hdr, {**fields, **changes})[0], expected)
                self.assertEqual(case.read(), wait)
                self.assertEqual(request('POST', path + '/interaction', headers, fields)[0], 409)
                for expected in (303, 409):
                    self.assertEqual(request('POST', path + '/interaction-recover', headers, fields)[0], expected)
            after = case.read()
            self.assertEqual(after['control'], wait['control'])
            self.assertEqual(after['decisions'][:-1], wait['decisions'])
            self.assertEqual(after['decisions'][-1]['kind'], 'interaction_expired_recovered')
            self.assertEqual(after['task_states'][row['task_name']], 'R')

    def test_recovery_rejects_ordinary_and_secret_waits(self):
        case = core.InteractionTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.submit('claim')
        for mode, fields, answers in (
                ('question', {'questions': [dict(kind='text_input', question='Notes?')]}, ['note']),
                ('env_secret', {'env_vars': [dict(name='API_KEY', required=False)]}, None)):
            wait = case.begin(mode, **fields)
            row = wait['decisions'][-1]
            with self.assertRaises(StaleInteraction):
                recover_expired_approval(case.binding.store, case.run_id, expected_revision=wait['revision'],
                                         claim_id=row['claim_id'], interaction_id=row['interaction_id'])
            self.assertEqual(case.read(), wait)
            if answers is not None:
                case.resolve(wait, 'hermes', answers)
