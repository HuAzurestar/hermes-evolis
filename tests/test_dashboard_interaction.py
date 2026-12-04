import unittest
from http.client import HTTPConnection
import os
import re
from urllib.parse import urlencode, urlsplit
from unittest.mock import patch

import test_dashboard_runs as fixtures


class InteractionHTTPTests(unittest.TestCase):
    setUp = fixtures.DashboardRunTests.setUp
    create = fixtures.DashboardRunTests.create

    def test_offline_batch_submission_returns_native_shaped_receipt_once(self):
        from evolis.interaction import begin_interaction
        actor, run = self.create(1)
        self.checkout.submit(actor, 'A', 'claim')
        store = self.binding.store
        snap = store.read(run)
        questions = [dict(question='Target?', kind='single_select', choices=['default']),
                     dict(question='Options?', kind='multi_select', choices=['one', 'two']),
                     dict(question='Notes?', kind='text_input', multiline=True, required=False)]
        begin_interaction(store, run, expected_revision=snap['revision'], task_name='A',
                          claim_id=snap['control']['claims']['A']['claim_id'], turn_id='turn', call_id='call',
                          mode='question', reason='Test batch', questions=questions)
        path = f'/p/default/runs/{run}'
        origin = 'http://127.0.0.1:8765'
        token = 'operator-' + 'a' * 32
        headers = {'X-Evolis-Operator-Proxy': token, 'Origin': origin, 'Sec-Fetch-Site': 'same-origin',
                   'Sec-Fetch-Mode': 'navigate', 'Sec-Fetch-User': '?1',
                   'Content-Type': 'application/x-www-form-urlencoded'}
        with patch.dict(os.environ, EVOLIS_DASHBOARD_ACTION_ORIGIN=origin,
                        EVOLIS_DASHBOARD_OPERATOR_PROXY_TOKEN=token), fixtures.serving(data_root=self.root) as url:
            conn = HTTPConnection(urlsplit(url).netloc, timeout=5)
            self.addCleanup(conn.close)
            conn.request('GET', path, headers=headers)
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            html = response.read().decode()
            form = re.search(rf'<form[^>]*action="{run}/interaction"[^>]*>(.*?)</form>', html, re.S)[1]
            fields = dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)">', form))
            body = urlencode({**fields, 'other_0': 'custom', 'answer_1': ['one', 'two']}, doseq=True)
            for status in (303, 409):
                conn.request('POST', path + '/interaction', body=body, headers=headers)
                response = conn.getresponse()
                self.assertEqual(response.status, status)
                response.read()
        state = store.read(run)
        self.assertEqual(state['task_states']['A'], 'R')
        result, offer = state['decisions'][-2:]
        self.assertEqual(result['interaction_result'], dict(outcome='submitted', responses=[
            dict(question='Target?', choices_offered=['default'], status='answered', user_response='custom'),
            dict(question='Options?', choices_offered=['one', 'two'], status='answered', user_response=['one', 'two']),
            dict(question='Notes?', choices_offered=None, status='skipped', user_response=None)]))
        self.assertEqual(offer['kind'], 'continuation_offer')

    def test_operator_only_masked_card_and_post_fences(self):
        actor, run = self.create(1)
        self.checkout.submit(actor, 'A', 'claim')
        store = self.binding.store
        snap = store.read(run)
        claim = snap['control']['claims']['A']
        from evolis.interaction import begin_interaction
        begin_interaction(store, run, expected_revision=snap['revision'], task_name='A', claim_id=claim['claim_id'],
                          turn_id='turn', call_id='call', mode='env_secret', reason='Provide key', env_vars=[dict(name='API_KEY')])
        path = f'/p/default/runs/{run}'
        origin = 'http://127.0.0.1:8765'
        token = 'operator-' + 'a'*32
        headers = {'X-Evolis-Operator-Proxy': token, 'Origin': origin, 'Sec-Fetch-Site': 'same-origin',
                   'Sec-Fetch-Mode': 'navigate', 'Sec-Fetch-User': '?1', 'Content-Type': 'application/x-www-form-urlencoded'}
        with patch.dict(os.environ, EVOLIS_DASHBOARD_ACTION_ORIGIN=origin, EVOLIS_DASHBOARD_OPERATOR_PROXY_TOKEN=token), fixtures.serving(data_root=self.root) as url:
            def http(method, target, hdr, body=None):
                conn = HTTPConnection(urlsplit(url).netloc, timeout=5)
                try:
                    conn.request(method, target, body=body, headers=hdr)
                    resp = conn.getresponse()
                    self.assertEqual(resp.getheader('Cache-Control'), 'no-store')
                    return resp.status, resp.read().decode()
                finally:
                    conn.close()
            self.assertNotIn('type="password"', http('GET', path, {})[1])
            status, html = http('GET', path, headers)
            self.assertEqual(status, 200)
            self.assertIn('type="password"', html)
            form = re.search(rf'<form[^>]*action="{run}/interaction"[^>]*>(.*?)</form>', html, re.S)[1]
            fields = dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)">', form))
            fields['env_0'] = 'secret-marker'
            for hdr, changes, expected in [(dict(headers, Origin='http://elsewhere'), {}, 403),
                                           (dict(headers, **{'Sec-Fetch-Site': 'cross-site'}), {}, 403),
                                           (dict(headers, **{'X-Evolis-Operator-Proxy': ''}), {}, 403),
                                           (headers, {'csrf': 'invalid'}, 403), (headers, {'revision': '0'}, 409),
                                           (headers, {'interaction_id': 'different'}, 409)]:
                status, msg = http('POST', path + '/interaction', hdr, urlencode({**fields, **changes}))
                self.assertEqual(status, expected)
                self.assertNotIn('secret-marker', msg)
            self.assertEqual(store.read(run)['revision'], snap['revision'] + 1)
            with patch.dict('sys.modules', {'evolis.core.interaction': None}):
                status, msg = http('POST', path + '/interaction', headers, urlencode(fields))
            self.assertEqual(status, 503)
            self.assertNotIn('secret-marker', msg)
            self.assertNotIn('secret-marker', repr(store.read(run)))


class FormTests(unittest.TestCase):
    def test_protected_card_disallows_other_even_if_spec_defaults_to_other(self):
        from evolis.dashboard_interaction import interaction_form, submit_interaction
        from unittest.mock import Mock
        snap = dict(run_id='1'*32, revision=2, control={})
        wait = dict(kind='interaction_wait', claim_id='claim', interaction_id='iid',
                    interaction_spec=dict(mode='question', questions=[dict(kind='single_select',
                                          question='Approve?', choices=['Yes', 'No'])]))
        candidate = dict(head_sha='a'*40)
        html = interaction_form(snap, 'token', wait, candidate)
        self.assertNotIn('name="other_', html)
        self.assertIn(candidate['head_sha'], html)
        store = Mock()
        store.read.return_value = snap
        fields = dict(run_id=[snap['run_id']], revision=['2'], claim_id=['claim'], interaction_id=['iid'], other_0=['Yes'])
        with patch('evolis.dashboard_clarify.pending_clarify', return_value=(wait, candidate)):
            with self.assertRaises(ValueError):
                submit_interaction(store, snap['run_id'], fields)

    def test_expired_approval_disables_form_and_rejects_post(self):
        from unittest.mock import Mock, patch
        from evolis.dashboard_clarify import clarify_form, submit_clarify, StaleClarify
        candidate = {'authorization': {'expires': 100}, 'head_sha': 'a'*40}
        wait = dict(kind='clarify_wait', claim_id='claim', call_id='call', retry_form=[dict(question='Approve?', choices=['Yes'])])
        snapshot = dict(run_id='1'*32, revision=2, control={}, decisions=[], task_states={})
        with patch('evolis.dashboard_clarify.pending_clarify', return_value=(wait, candidate)):
            html = clarify_form(snapshot, 'csrf')
            self.assertIn('已过期', html)
            self.assertIn('disabled', html)
            store = Mock()
            store.read.return_value = snapshot
            with self.assertRaisesRegex(StaleClarify, 'expired'):
                submit_clarify(store, snapshot['run_id'], {})
            store.commit.assert_not_called()

    def test_secret_controls_and_transport(self):
        from evolis.dashboard_interaction import env_controls, env_values, secure_origin
        variables = [dict(name='API_KEY', label='API key', description='<private>'),
                     dict(name='API_TOKEN', required=False, scope='profile')]
        html = env_controls(variables)
        self.assertEqual(html.count('type="password"'), 2)
        self.assertIn('autocomplete="off"', html)
        self.assertIn('&lt;private&gt;', html)
        self.assertIn('name="profile_1"', html)
        self.assertEqual(env_values(variables, {'env_0': ['  value  '], 'env_1': ['']}), {'API_KEY': '  value  '})
        with self.assertRaises(ValueError):
            env_values(variables, {'env_0': ['a'], 'env_1': ['b']})
        with self.assertRaises(ValueError):
            env_values(variables, {'env_0': ['a', 'b']})
        for origin in ('https://dashboard.test', 'http://127.0.0.1:9000', 'http://[::1]:9000'):
            self.assertTrue(secure_origin(origin))
        for origin in ('http://dashboard.test', 'http://localhost', 'http://127.0.0.1@remote',
                       'http://127.0.0.1/path', 'https://remote/?q', 'http://127.0.0.1:bad'):
            self.assertFalse(secure_origin(origin))

    def test_question_batch(self):
        from evolis.dashboard_interaction import question_controls, question_answers
        questions = [dict(question='Choose <one>', kind='single_select', choices=['A']),
                     dict(question='Choose several', kind='multi_select', choices=['A', 'B']),
                     dict(question='Details', kind='text_input', placeholder='Notes', multiline=True),
                     dict(question='Optional', kind='text_input', required=False)]
        html = question_controls(questions)
        for element in ('Choose &lt;one&gt;', 'type="radio"', 'type="checkbox"', 'type="text"',
                        'name="other_0"', '<textarea', 'placeholder="Notes"', 'maxlength="4096"'):
            self.assertIn(element, html)
        fields = {'other_0': ['custom'], 'answer_1': ['A', 'B'], 'other_1': ['C'], 'answer_2': ['details']}
        self.assertEqual(question_answers(questions, fields), ['custom', ['A', 'B', 'C'], 'details', ''])
        other_radio = re.search(r'type="radio" name="answer_0" value="([^"]+)"[^>]*> 其他', html)[1]
        self.assertEqual(question_answers(questions, {**fields, 'answer_0': [other_radio]})[0], 'custom')
        for invalid in ({**fields, 'answer_0': ['A']}, {**fields, 'answer_1': ['C']},
                        {**fields, 'answer_2': ['X' * 4097]}, {**fields, 'other_3': ['x']}):
            with self.assertRaises(ValueError):
                question_answers(questions, invalid)
        protected = [dict(question='Approve?', kind='single_select', choices=['Yes'], allow_other=False)]
        self.assertNotIn('name="other_', question_controls(protected))
        with self.assertRaises(ValueError):
            question_answers(protected, {'other_0': ['Yes']})
