from http.client import HTTPConnection
import os
import re
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit
import unittest

from legacy_block_fixture import HistoricalClarify
from evolis.clarify import question_contract, retry_form
from evolis.continuation import Continuation, _message, pending_clarify_wake
from evolis.dashboard_clarify import submit_clarify
from evolis.query import Queries
from evolis.session_binding import Caller
from evolis.trajectory import TrajectoryStore
from test_dashboard_runs import DashboardRunTests, serving


class DashboardClarifyTests(unittest.TestCase):
    setUp = DashboardRunTests.setUp
    create = DashboardRunTests.create

    def wait(self):
        actor = Caller('dashboard-session', 'agent:main:local:dm:fixture')
        run = self.binding.run(actor, {'workflow_name': 'demo'}, self.registry)['run_id']
        self.checkout.submit(actor, 'A', 'claim')
        flow = HistoricalClarify(self.binding)
        question = dict(qid='q0', question='Confirm <fixture>?',
                        choices_offered=['No', 'private-clarify-fixture'], multi_select=False)
        contract = question_contract([question])
        flow.register(actor, 'turn', 'call', 'request', flow.capture(actor, 'turn'), contract, retry_form([question]))
        flow.resolved(actor, 'turn', 'call', 'request', 'timed_out')
        flow.result(actor, 'turn', 'call', None, contract)
        self.binding.finalize_session(actor.session_id)
        return run

    def test_timed_out_detached_form_and_origin_csrf_fences(self):
        run = self.wait()
        path = f'/p/default/runs/{run}'
        store = self.binding.store
        before = store.read(run)
        origin = 'https://dashboard.test'
        proxy_token = 'operator-fixture-' + 'a' * 32
        headers = {'X-Evolis-Operator-Proxy': proxy_token, 'Origin': origin,
                   'Sec-Fetch-Site': 'same-origin', 'Sec-Fetch-Mode': 'navigate', 'Sec-Fetch-User': '?1',
                   'Content-Type': 'application/x-www-form-urlencoded'}
        with patch.dict(os.environ, {'EVOLIS_DASHBOARD_ACTION_ORIGIN': origin,
                                     'EVOLIS_DASHBOARD_OPERATOR_PROXY_TOKEN': proxy_token,
                                     'EVOLIS_DASHBOARD_OPERATOR_BASE_PATH': '/evolis'}), \
                patch('evolis.dashboard_wake.detached_retry'), serving(data_root=self.root) as url:
            def http(method, target, data=None, req_headers=None):
                conn = HTTPConnection(urlsplit(url).netloc, timeout=5)
                try:
                    conn.request(method, target, body=data, headers=req_headers or {})
                    response = conn.getresponse()
                    return response.status, response.read().decode(), response.getheader('Location')
                finally:
                    conn.close()

            self.assertNotIn('name="csrf"', http('GET', path)[1])
            listing = http('GET', '/p/default/runs', req_headers=headers)[1]
            self.assertIn(f'href="/evolis{path}"', listing)
            self.assertIn('action="/evolis/p/default/runs"', listing)
            self.assertIn(f'href="{path}"', http('GET', '/p/default/runs')[1])
            status, html, _ = http('GET', path, req_headers={'X-Evolis-Operator-Proxy': proxy_token})
            self.assertEqual(status, 200)
            self.assertIn('原会话已结束', html)
            self.assertIn('Confirm &lt;fixture&gt;?', html)
            self.assertIn(f'action="{run}/clarify"', html)
            self.assertIn(f'href="/evolis{path}/tasks/A"', html)
            form = re.search(rf'<form\b[^>]*action="{run}/clarify"[^>]*>(.*?)</form>', html, re.DOTALL)
            self.assertIsNotNone(form)
            fields = dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)">', form.group(1)))
            self.assertIn('待确认', http('GET', '/p/default/runs')[1])
            fields['answer_0'] = 'private-clarify-fixture'
            for key, bad, status in [('csrf', 'bad', 403), ('revision', '0', 409), ('call_id', 'old', 409),
                                     ('claim_id', 'old', 409), ('run_id', '0' * 32, 409),
                                     ('head_sha', 'a' * 40, 409), ('answer_0', 'Other', 400)]:
                with self.subTest(key=key):
                    self.assertEqual(http('POST', path + '/clarify', urlencode(dict(fields, **{key: bad})), headers)[0], status)
                    self.assertEqual(store.read(run), before)
            for req_headers in (dict(headers, Origin='https://cross.test'),
                                {k: v for k, v in headers.items() if k != 'X-Evolis-Operator-Proxy'},
                                {k: v for k, v in headers.items() if k != 'Sec-Fetch-User'}):
                self.assertEqual(http('POST', path + '/clarify', urlencode(fields), req_headers)[0], 403)
                self.assertEqual(store.read(run), before)
            status, _, location = http('POST', path + '/clarify', urlencode(fields), headers)
            self.assertEqual((status, location), (303, '../' + run))
            self.assertEqual(http('POST', path + '/clarify', urlencode(fields), headers)[0], 409)
            after = store.read(run)
            self.assertIn('手动重试唤醒', http('GET', path, req_headers=headers)[1])
            read_only = http('GET', path)[1]
            self.assertIn('待唤醒', read_only)
            self.assertIn('hermes --profile default chat --resume dashboard-session', read_only)
            self.assertNotIn('手动重试唤醒', read_only)
            retry = {k: fields[k] for k in ('csrf', 'run_id')}
            retry['revision'] = after['revision']
            self.assertEqual(http('POST', path + '/wake', urlencode(retry), headers)[0], 303)
            self.assertEqual(http('POST', path + '/wake', urlencode(retry), headers)[0], 303)
            self.assertEqual(store.read(run), after)
            offer = pending_clarify_wake(store.read(run), ())
            self.assertIsNotNone(offer)
            from evolis.adapters.hermes.wake_state import WakeState
            self.assertEqual(WakeState(self.binding.profile_root).requests(), [(run, offer['delivery_id'], 'cli_resume')])
            consumer = Continuation(self.binding, lambda *args, **kwargs: False)
            message = _message(offer['delivery_id'])
            result = consumer.consume(Caller('dashboard-session', 'agent:main:local:dm:new'), 'reconnected', message)
            self.assertIn('"user_response": "private-clarify-fixture"', result['context'])
            self.assertIn('"choices_offered": ["No", "private-clarify-fixture"]', result['context'])
            self.assertNotIn('dashboard_response', repr(Queries(self.root).task_detail(run, 'A')))
            events = repr(list(TrajectoryStore(self.root).events()))
            self.assertIn('run.clarify_result', events)
            self.assertNotIn('private-clarify-fixture', events)
            self.assertNotIn('dashboard_response', events)
            self.assertNotIn('retry_form', events)
        updated = store.read(run)
        self.assertEqual(updated['task_states']['A'], 'R')
        results = [row for row in updated['decisions'] if row.get('source') == 'evolis_dashboard'
                   and row.get('kind') == 'clarify_result']
        self.assertEqual(len(results), 1)
        self.assertEqual((results[0]['reason'], results[0]['call_id']), ('sufficient', 'call'))
        self.assertNotIn('user_response', results[0])

    def test_concurrent_revision_conflict_never_retries(self):
        run = self.wait()
        store = self.binding.store
        old = store.read(run)
        fields = {'run_id': [run], 'revision': [str(old['revision'])], 'call_id': ['call'],
                  'claim_id': [old['control']['claims']['A']['claim_id']], 'head_sha': [''],
                  'answer_0': ['private-clarify-fixture']}
        commit = store.commit

        def race(run_id, **kwargs):
            commit(run_id, expected_revision=old['revision'], task_states={}, decision={'kind': 'test_concurrent'})
            return commit(run_id, **kwargs)

        from evolis.run_store import RunConflictError
        with patch.object(store, 'commit', side_effect=race) as requested:
            with self.assertRaises(RunConflictError):
                submit_clarify(store, run, fields)
            requested.assert_called_once()
        self.assertEqual(store.read(run)['task_states']['A'], 'B')


# Imported fixture helpers, not an additional copy of its suite.
del DashboardRunTests
