"""Operator Run mutations through a real prefix-stripping proxy and committed store."""

import json
import os
from contextlib import closing
from http.client import HTTPConnection
from unittest import TestCase, skipUnless
from unittest.mock import patch
from urllib.parse import urlsplit

import test_dashboard_api_runtime as runtime
import test_interaction_recovery as recovery
from evolis.core.trajectory.trajectory import TrajectoryStore
from evolis.core.trajectory.trajectory_rsi import annotations
from evolis.surfaces.dashboard import dashboard_react


class RunMutationTests(TestCase):
    def setUp(self):
        self.fixture = runtime.CombinedDashboardTests()
        self.addCleanup(self.fixture.doCleanups)
        helper = recovery.RecoveryTests()
        self.addCleanup(helper.doCleanups)
        self.case, _, _, _, self.waiting = helper.protected_wait()
        self.site = self.fixture.browser_site(self.case.binding.profile_root, True)
        self.headers = {'Origin': self.site.removesuffix(runtime.MOUNT), 'Cookie': 'operator=fixture',
                        'X-Evolis-CSRF': self.fixture.server.run_action_token, 'Sec-Fetch-Site': 'same-origin'}
        self.base = f'/api/v1/profiles/default/runs/{self.case.run_id}'

    def post(self, action, payload, headers=None):
        return runtime.post_json(f'{self.site}{self.base}/{action}', payload,
                                 self.headers if headers is None else headers)

    def test_feedback_appends_observation_without_changing_run(self):
        action = 'rsi/feedback'
        store = TrajectoryStore(self.case.binding.profile_root)
        payload = {'label': 'ui_quality', 'note': 'Fixture feedback'}
        self.assertEqual(self.post(action, payload, {**self.headers, 'X-Evolis-CSRF': ''})[0], 403)
        self.assertEqual(self.post(action, {**payload, 'note': 'one\ntwo'})[0], 400)
        self.assertEqual(self.post(action, {**payload, 'task': 'nonexistent'})[0], 404)
        self.assertEqual(annotations(store, run_id=self.case.run_id), [])
        status, receipt = self.post(action, payload)
        self.assertEqual(status, 200)
        observed, = annotations(store, run_id=self.case.run_id)
        self.assertEqual(observed['event_id'], receipt['event_id'])
        self.assertEqual((observed['outcome_label'], observed['note']), ('ui_quality', 'Fixture feedback'))
        self.assertEqual(self.case.read(), self.waiting)

    def test_feedback_history_is_operator_only_and_bounded(self):
        action = 'rsi/feedback'
        path = self.base + '/' + action
        self.assertEqual(self.fixture.get(path)[0], 403)
        for i in range(11):
            self.assertEqual(self.post(action, {'label': 'pass', 'note': f'feedback {i}'})[0], 200)
        target = urlsplit(self.site + path)
        with (patch.object(TrajectoryStore, '_sync', side_effect=AssertionError('Read attempted replay')),
              closing(HTTPConnection(target.netloc, timeout=5)) as connection):
            connection.request('GET', target.path, headers={'Cookie': 'operator=fixture'})
            reply = connection.getresponse()
            self.assertEqual(reply.status, 200)
            entries = json.loads(reply.read())['entries']
        self.assertEqual([row['note'] for row in entries],
                         [f'feedback {i}' for i in range(10, 0, -1)])

    def test_host_approval_routes_are_operator_only_and_keep_the_bound_revision(self):
        from evolis.surfaces.dashboard_api import run_actions

        revision = self.case.read()['revision']
        identity = dict(request_id='fixture-prompt', instance_id='fixture-owner', authority_epoch=2)
        offer = dict(identity, choices=['once', 'always', 'deny'])
        proposals = [offer]

        class FixtureBridge:
            def __init__(self, root, *, approval_fence=None):
                self.fence = approval_fence

            def pending_approvals(self, session_id):
                return dict(status='ready', approvals=proposals[:])

            def respond_approval(self, session_id, **response):
                assert self.fence is not None
                with self.fence():
                    if response != dict(identity, choice='once') or not proposals:
                        return dict(status='refused')
                    proposals.pop()
                    return dict(status='resolved')

        inspect = {'expected_revision': revision}
        answer = dict(inspect, **identity, choice='once')
        with patch.object(run_actions, 'GatewayBridge', FixtureBridge):
            self.assertEqual(self.post('host-approvals/inspect', inspect, {**self.headers, 'X-Evolis-CSRF': ''})[0], 403)
            self.assertEqual(self.post('host-approvals/respond', answer, {**self.headers, 'Origin': 'https://other.test'})[0], 403)
            self.assertEqual(self.post('host-approvals/respond', dict(answer, choice='always'))[0], 400)
            self.assertEqual(self.post('host-approvals/respond', dict(answer, expected_revision=revision - 1))[0], 409)
            self.assertEqual(self.post('host-approvals/inspect', inspect),
                             (200, dict(status='ready', approvals=[dict(offer, choices=['once', 'deny'])])))
            self.assertEqual(len(proposals), 1)
            self.assertEqual(self.post('host-approvals/respond', answer), (200, {'status': 'resolved'}))
            self.assertEqual(self.post('host-approvals/inspect', inspect), (200, {'status': 'ready', 'approvals': []}))
            self.assertEqual(self.post('host-approvals/respond', answer), (200, {'status': 'refused'}))
        self.assertEqual(self.case.read()['revision'], revision)

    def test_cancel_requires_operator_origin_csrf_confirmation_and_current_revision(self):
        revision = self.waiting['revision']
        payload = {'expected_revision': revision, 'confirm': 'cancel', 'reason': 'fixture'}
        self.assertEqual(self.post('cancel', payload, {**self.headers, 'Origin': 'https://other.test'})[0], 403)
        self.assertEqual(self.post('cancel', payload, {**self.headers, 'X-Evolis-CSRF': ''})[0], 403)
        self.assertEqual(self.post('cancel', {'expected_revision': revision})[0], 400)
        self.assertEqual(self.post('cancel', {**payload, 'expected_revision': revision - 1})[0], 409)
        self.assertEqual(self.case.read()['revision'], revision)
        status, receipt = self.post('cancel', payload)
        self.assertEqual((status, receipt), (200, {'run_id': self.case.run_id, 'revision': revision + 1}))
        after = self.case.read()
        self.assertEqual(after['revision'], receipt['revision'])
        self.assertFalse(after['control']['execution_allowed'])
        self.assertEqual(after['decisions'][-1]['kind'], 'run_cancel')
        self.assertEqual(self.post('cancel', payload)[0], 409)

    def test_benchmark_reads_only_committed_metadata(self):
        store = TrajectoryStore(self.case.binding.profile_root)
        self.assertEqual(self.post('rsi/feedback', {'label': 'ui_quality', 'note': 'private marker'})[0], 200)
        path = self.base + '/rsi/benchmark'
        with patch.object(TrajectoryStore, '_sync', side_effect=AssertionError('Read attempted replay')):
            status, _, body = self.fixture.get(path)
            self.assertEqual(status, 200)
            artifact = json.loads(body)
            self.assertTrue(artifact['artifact']['cases'])
            self.assertNotIn('private marker', json.dumps(artifact))
            self.assertNotIn(self.case.run_id, json.dumps(artifact))
            self.assertEqual(json.loads(self.fixture.get(path + '?selection=rework')[2])['artifact']['cases'], [])
            self.assertEqual(self.fixture.get(path + '?selection=invalid')[0], 400)
            self.assertEqual(self.fixture.get(path + '?task=nonexistent')[0], 404)
            store.index.unlink()
            self.assertEqual(self.fixture.get(path)[0], 503)
            self.assertFalse(store.index.exists())

    @skipUnless(os.environ.get('EVOLIS_TEST_BROWSER') == '1', 'set EVOLIS_TEST_BROWSER=1')
    def test_browser_confirms_cancellation_only_on_operator_latest_view(self):
        from playwright.sync_api import expect, sync_playwright

        path = f'/p/default/runs/{self.case.run_id}'
        self.assertEqual(self.fixture.get(self.base + '/actions')[0], 403)
        with (patch.object(dashboard_react, 'BUNDLE_ROOT', runtime.fixtures.PACKAGED_BUNDLE),
              sync_playwright() as playwright, playwright.chromium.launch() as browser):
            page = browser.new_page()
            page.goto(self.fixture.server.url + path)
            expect(page.get_by_role('heading', name='Run trace')).to_be_visible()
            expect(page.get_by_role('region', name='Run actions')).to_have_count(0)
            page.context.add_cookies([{'name': 'operator', 'value': 'fixture', 'url': self.site}])
            revision = self.waiting['revision']
            page.goto(f'{self.site}{path}?revision={revision}')
            expect(page.get_by_text(f'Viewing committed revision {revision}.')).to_be_visible()
            expect(page.get_by_role('region', name='Run actions')).to_have_count(0)
            page.goto(self.site + path)
            page.get_by_text('RSI feedback', exact=True).click()
            page.get_by_label('Feedback label').select_option('ui_quality')
            page.get_by_label('Feedback note (optional)').fill('Browser feedback')
            page.get_by_role('button', name='Save feedback', exact=True).click()
            expect(page.get_by_text('Feedback recorded.', exact=True)).to_be_visible()
            expect(page.get_by_role('list', name='Recent feedback')).to_contain_text('Browser feedback')
            observed, = annotations(TrajectoryStore(self.case.binding.profile_root), run_id=self.case.run_id)
            self.assertEqual((observed['outcome_label'], observed['note']), ('ui_quality', 'Browser feedback'))
            page.get_by_text('RSI benchmark', exact=True).click()
            preview = page.get_by_label('Benchmark JSON', exact=True)
            expect(preview).to_be_visible()
            with page.expect_download() as pending_download:
                page.get_by_role('button', name='Download benchmark JSON', exact=True).click()
            downloaded = pending_download.value
            self.assertEqual(downloaded.suggested_filename, 'evolis-benchmark.json')
            self.assertEqual(json.loads(downloaded.path().read_text()), json.loads(preview.inner_text()))
            page.get_by_role('button', name='Cancel Run', exact=True).click()
            self.assertEqual(self.case.read()['revision'], revision)
            page.get_by_label('Cancellation reason (optional)', exact=True).fill('Browser fixture')
            page.get_by_role('button', name='Confirm cancellation', exact=True).click()
            expect(page.get_by_text(f'Recorded at Run revision {revision + 1}.')).to_be_visible()
            expect(page.get_by_role('button', name='Cancel Run', exact=True)).to_have_count(0)
            self.assertEqual(self.case.read()['decisions'][-1]['kind'], 'run_cancel')
            self.assertEqual(self.case.read()['decisions'][-1]['reason'], 'Browser fixture')
            page.close()

    @skipUnless(os.environ.get('EVOLIS_TEST_BROWSER') == '1', 'set EVOLIS_TEST_BROWSER=1')
    def test_approval_recovery_requires_separate_confirmation(self):
        from playwright.sync_api import expect, sync_playwright

        with (patch.object(dashboard_react, 'BUNDLE_ROOT', runtime.fixtures.PACKAGED_BUNDLE),
              sync_playwright() as playwright, playwright.chromium.launch() as browser):
            page = browser.new_page()
            page.set_default_timeout(5000)
            page.context.add_cookies([{'name': 'operator', 'value': 'fixture', 'url': self.site}])
            page.goto(f'{self.site}/p/default/approvals?run={self.case.run_id}')
            recover = page.get_by_role('button', name='Recover expired interaction', exact=True)
            confirm = page.get_by_role('button', name='Confirm recovery', exact=True)
            recover.click()
            expect(confirm).to_be_visible()
            page.get_by_role('button', name='Keep expired offer').click()
            expect(confirm).to_have_count(0)
            self.assertEqual(self.case.read(), self.waiting)
            recover.click()
            with page.expect_response(lambda response: response.url.endswith('/interaction-recover')) as response:
                confirm.click()
            self.assertEqual(response.value.status, 200)
            after = self.case.read()
            self.assertEqual(after['revision'], self.waiting['revision'] + 1)
            self.assertEqual(after['decisions'][-1]['kind'], 'interaction_expired_recovered')
            self.assertNotIn('interaction_result', after['decisions'][-1])
            expect(recover).to_have_count(0)

    @skipUnless(os.environ.get('EVOLIS_TEST_BROWSER') == '1', 'set EVOLIS_TEST_BROWSER=1')
    def test_browser_pauses_and_resumes_without_answering(self):
        from playwright.sync_api import expect, sync_playwright

        with (patch.object(dashboard_react, 'BUNDLE_ROOT', runtime.fixtures.PACKAGED_BUNDLE),
              sync_playwright() as playwright, playwright.chromium.launch() as browser):
            page = browser.new_page()
            page.set_default_timeout(5000)
            page.context.add_cookies([{'name': 'operator', 'value': 'fixture', 'url': self.site}])
            page.goto(f'{self.site}/p/default/runs/{self.case.run_id}')
            pause = page.get_by_role('button', name='Pause new execution', exact=True)
            pause.click()
            page.get_by_role('button', name='Keep current state').click()
            self.assertEqual(self.case.read(), self.waiting)
            pause.click()
            page.get_by_role('button', name='Confirm pause', exact=True).click()
            resume = page.get_by_role('button', name='Resume execution permission', exact=True)
            expect(resume).to_be_visible()
            paused = self.case.read()
            self.assertFalse(paused['control']['execution_allowed'])
            self.assertEqual(paused['decisions'][-1]['kind'], 'run_stop')
            self.assertEqual(self.post('resume', {'expected_revision': self.waiting['revision']})[0], 409)
            self.assertEqual(self.case.read(), paused)
            resume.click()
            page.get_by_role('button', name='Confirm resume', exact=True).click()
            expect(pause).to_be_visible()
            resumed = self.case.read()
            self.assertTrue(resumed['control']['execution_allowed'])
            self.assertEqual(resumed['decisions'][-1]['kind'], 'run_resume')
            self.assertEqual(resumed['task_states'], self.waiting['task_states'])

    def test_recovers_expired_interaction_without_answer_or_unrelated_retry(self):
        revision = self.waiting['revision']
        row = self.waiting['decisions'][-1]
        for action in ('wake', 'retry-ready'):
            self.assertEqual(self.post(action, {'expected_revision': revision})[0], 409)
        payload = {'expected_revision': revision, 'claim_id': row['claim_id'], 'interaction_id': row['interaction_id']}
        self.assertEqual(self.post('interaction-recover', {**payload, 'answer': 'approve'})[0], 400)
        self.assertEqual(self.post('interaction-recover', {**payload, 'claim_id': 'wrong'})[0], 409)
        self.assertEqual(self.case.read()['revision'], revision)
        status, receipt = self.post('interaction-recover', payload)
        self.assertEqual((status, receipt), (200, {'run_id': self.case.run_id, 'revision': revision + 1}))
        after = self.case.read()
        self.assertEqual(after['revision'], receipt['revision'])
        self.assertEqual(after['decisions'][-1]['kind'], 'interaction_expired_recovered')
        self.assertNotIn('interaction_result', after['decisions'][-1])

    def test_ready_retry_records_one_request_for_the_committed_blocker(self):
        row = self.waiting['decisions'][-1]
        payload = {'expected_revision': self.waiting['revision'], 'claim_id': row['claim_id'],
                   'interaction_id': row['interaction_id']}
        self.assertEqual(self.post('interaction-recover', payload)[0], 200)
        snapshot = self.case.read()
        task = row['task_name']
        control = snapshot['control']
        scope = {'task_name': task, 'tool_name': 'evolis_land_promote', 'stop_revision': control.get('stop_revision'),
                 'claim_id': row['claim_id'], 'binding_id': control['binding']['binding_id'], 'call_id': 'ready-call'}
        self.case.append({**scope, 'kind': 'delivery_write_intent', 'write_key': 'ready:fixture',
                          'ready_scope': {'candidate': {'pr_number': 1, 'base_sha': 'a' * 40, 'head_sha': 'b' * 40}}})
        blocked = self.case.append({**scope, 'kind': 'task_tool_finished', 'status': 'error', 'ready_blocker': True})
        status, receipt = self.post('retry-ready', {'expected_revision': blocked['revision']})
        self.assertEqual(status, 200)
        after = self.case.read()
        self.assertEqual(after['revision'], receipt['revision'])
        decision = after['decisions'][-1]
        self.assertEqual((decision['kind'], decision['blocked_call_id']), ('ready_retry_requested', 'ready-call'))
        self.assertEqual(self.post('retry-ready', {'expected_revision': after['revision']})[0], 409)
        self.assertEqual(self.case.read()['revision'], after['revision'])
