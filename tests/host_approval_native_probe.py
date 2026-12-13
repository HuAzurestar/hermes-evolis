"""Isolated installed-wheel smoke using Hermes' real dispatch, queue and timeout.

Run via the pinned Hermes Python with PATH/PYTHONPATH restricted to the fixture
and HERMES_EXEC_ASK=1, as set by the gateway.
The Profile must be empty. No model or external gateway is used. The fixture
operator can answer only its own disposable retry request.
"""

import json
from os import environ
from pathlib import Path
from sys import argv
from time import monotonic
from unittest.mock import patch

from approval import context, gate
from hermes_cli import plugins
from hermes_constants import get_hermes_home
from tools import code_execution_tool  # noqa: F401 -- register the native tool
from tools.calls import handle_function_call

import evolis._plugin as plugin
from evolis._plugin.host_signals import approval_block
from evolis.core.continuation import pending_clarify_wake
from evolis.core.continuation_state import ExecutionObservation
from evolis.core.interaction import begin_interaction
from evolis.core.query import Queries
from evolis.core.run_events import read_observations
from evolis.surfaces.dashboard.dashboard_interaction import submit_interaction
from evolis.surfaces.dashboard.dashboard_runs import RunViews
from evolis.surfaces.dashboard_api.read_runs import get_run
from test_guides import Host

_READY = 'Ready; no permission to resubmit'
_RESUBMIT = 'Resubmit the exact fixture operation once; still require Hermes approval'


def invoke_script(marker, turn):
    return json.loads(handle_function_call(
        'execute_code', {'code': f'from pathlib import Path\nwith Path({str(marker)!r}).open("a") as f:\n f.write("1")'},
        task_id='fixture-task', session_id='fixture-session', turn_id=turn,
        tool_call_id=f'{turn}-call', enabled_tools=[]))


def dashboard_reply(store, run, *, form, answer):
    expired = store.read(run)
    claim = expired['control']['claims']['A']['claim_id']
    waiting = begin_interaction(store, run, expected_revision=expired['revision'], task_name='A',
                                claim_id=claim, turn_id=f'{form}-turn', call_id=form, mode='question',
                                reason='Fixture operator response',
                                questions=[dict(kind='text_input', question='What may the fixture do next?')])
    assert waiting['task_states']['A'] == 'B'
    resolved = submit_interaction(store, run, dict(run_id=[run], revision=[str(waiting['revision'])],
                                  claim_id=[claim], interaction_id=[waiting['decisions'][-1]['interaction_id']],
                                  answer_0=[answer]))
    wake = pending_clarify_wake(resolved, read_observations(store, resolved))
    assert wake and resolved['decisions'][-2]['host_approval_wait_retained']['approval_call'] == (
        next(row['approval_call'] for row in reversed(expired['decisions']) if 'approval_call' in row))
    return f"[Evolis continuation:{wake['delivery_id']}]"


def consume_reply(delivery, turn):
    return plugins.invoke_hook('pre_llm_call', session_id='fixture-session', turn_id=turn, user_message=delivery)


def handle_fixture_reply(delivery, turn, marker):
    rows = consume_reply(delivery, turn)
    # Scripted model boundary: only the consumed, explicit fixture answer
    # permits issuing a new request. The native host still decides execution.
    if any(_RESUBMIT in row.get('context', '') for row in rows):
        return invoke_script(marker, turn)
    return None


def checked_pending_projection(root, run):
    def observe(snapshot):
        if gate.get_pending_gateway_approval('fixture-route') is None:
            return None
        return ExecutionObservation(run, snapshot['revision'], snapshot['control']['binding']['binding_id'],
                                    'approval_pending')
    queries = Queries(root, state_observer=observe)
    shown = queries.run_show(run)
    views = RunViews(root, profile='pola184-fixture')
    with patch.object(views, 'queries', queries):
        detail = get_run(views, run, {})
    assert shown['execution_reason'] == 'host_approval_pending' and 'stalled_alert' not in shown
    assert (detail.activity, detail.status_label, detail.wait_cause) == ('awaiting_human', '等待宿主审批', None)


def main(retry):
    root = get_hermes_home().resolve()
    assert environ.get('HERMES_EXEC_ASK') == '1', 'Run with the native gateway ask mode enabled'
    assert root.name == 'pola184-fixture' and not any((root / name).exists() for name in (
        'config.yaml', 'task', 'workflow', 'evolis', 'state.db'))
    (root / 'config.yaml').write_text('approvals:\n  mode: manual\n  timeout: 2\n', encoding='utf-8')
    (root / 'workflow').mkdir()
    (root / 'task').mkdir()
    (root / 'workflow/demo.yaml').write_text(
        'schema: evolis.workflow/v1\nid: demo\ntasks:\n  - {id: A, uses: a, rely: []}\n', encoding='utf-8')
    (root / 'task/a.yaml').write_text('title: a\nguide: demo\ntools: []\nacceptance: []\n', encoding='utf-8')
    class ProbeHost(Host):
        def on_unload(self, _callback):
            pass

    host = ProbeHost()
    manager = plugins.PluginManager(scope_key=str(root))
    marker = root / 'must-not-exist'
    presented = []
    projected = []

    def notify(data):
        # The real native queue must contain this exact pending request during notification.
        pending = gate.get_pending_gateway_approval('fixture-route')
        assert pending is not None and pending['request_id'] == data['request_id']
        presented.append(data['request_id'])  # Only retain the opaque ID.
        if len(presented) == 2:
            checked_pending_projection(root, run)
            projected.append(pending['request_id'])
            if retry == 'notify_failed':
                raise RuntimeError('fixture notifier unavailable')
        if retry in ('once', 'deny') and len(presented) == 2:
            # Prove that the expired request cannot answer the new card. The
            # fixture's local transport models delivery; the real queue settles it.
            assert not gate.resolve_gateway_approval('fixture-route', retry, request_id=presented[0])
            assert gate.resolve_gateway_approval('fixture-route', retry, request_id=presented[1]) == 1
            assert not gate.resolve_gateway_approval('fixture-route', retry, request_id=presented[1])

    with (patch.object(plugin, '_host_caller', side_effect=lambda sid, _root: (sid, 'fixture-route')),
          patch.object(plugin, 'start_background_services'),
          patch.object(plugins, '_delivery_manager', return_value=manager)):
        plugin.register(host)
        manager._hooks.update(host.hooks)
        run = json.loads(host.tools['evolis_run']({'workflow_name': 'demo'}, session_id='fixture-session'))['run_id']
        assert json.loads(host.tools['evolis_checkout'](
            {'task_name': 'A', 'action': 'claim'}, session_id='fixture-session'))['accepted']
        assert context._get_approval_timeout() == 2 and context._get_approval_mode() == 'manual'
        key = context.set_current_session_key('fixture-route')
        gate.register_gateway_notify('fixture-route', notify)
        start = monotonic()
        try:
            payload = invoke_script(marker, 'fixture-turn')
            assert gate.get_pending_gateway_approval('fixture-route') is None
            elapsed = monotonic() - start
            assert elapsed >= 1.9 and len(presented) == 1 and not marker.exists(), (elapsed, len(presented), payload)
            assert payload['tool_calls_made'] == payload['duration_seconds'] == 0
            assert approval_block('execute_code', payload) == 'timeout'
            store = Queries(root).store
            delivery = dashboard_reply(store, run, form='readiness', answer=_READY)
            contexts = consume_reply(delivery, 'reply-turn')
            assert any(_READY in row.get('context', '') for row in contexts)
            plugins.invoke_hook('post_llm_call', session_id='fixture-session', turn_id='reply-turn',
                                user_message=delivery)
            assert not host.sent and len(presented) == 1
            consent = dashboard_reply(store, run, form='explicit-resubmission', answer=_RESUBMIT)
            fresh = handle_fixture_reply(consent, 'resubmitted', marker)
            assert fresh is not None
            assert handle_fixture_reply(consent, 'replay', marker) is None
            assert gate.get_pending_gateway_approval('fixture-route') is None
            assert len(presented) == 2 and presented[0] != presented[1]
            assert projected == presented[1:]
            assert (marker.read_text(encoding='utf-8') if marker.exists() else '') == ('1' if retry == 'once' else '')
            if retry in ('deny', 'timeout'):
                assert approval_block('execute_code', fresh) == ('denied' if retry == 'deny' else 'timeout')
            elif retry == 'notify_failed':
                assert fresh['tool_calls_made'] == 0 and 'Failed to send' in fresh['error']
            plugins.invoke_hook('post_llm_call', session_id='fixture-session', turn_id='resubmitted',
                                user_message=consent)
        finally:
            gate.unregister_gateway_notify('fixture-route')
            context.reset_current_session_key(key)
        if retry != 'once':
            assert not host.sent
        plugins.invoke_hook('on_session_finalize', session_id='fixture-session', reason='ended')
        shown = Queries(root).run_show(run)
        detail = get_run(RunViews(root, profile='pola184-fixture'), run, {})
        assert shown['control_state'] == 'session_ended' and detail.pending_interaction is None
        if retry != 'once':
            assert shown['execution_reason'] == 'hermes_host_approval_blocked'
            assert shown['stalled_alert']['outcome'] == ('denied' if retry == 'deny' else retry)
            assert shown['stalled_alert']['executed'] is False and detail.activity == 'awaiting_human'
        else:
            assert 'stalled_alert' not in shown
            assert any(row['kind'] == 'stalled_alert_cleared' for row in shown['decisions'])
        assert str(marker) not in json.dumps(Queries(root).run_snapshot(run))
        print(json.dumps(dict(run_id=run, revision=shown['revision'], elapsed_seconds=round(elapsed, 3),
                              retry=retry, real_requests=len(presented), pending_after=0, marker_created=marker.exists(),
                              tool_calls_made=payload['tool_calls_made'], activity=detail.activity,
                              wait_cause=detail.wait_cause, approval=shown.get('stalled_alert'),
                              installed_plugin=str(Path(plugin.__file__).resolve())), ensure_ascii=False))


if __name__ == '__main__':
    assert len(argv) == 2 and argv[1] in ('once', 'deny', 'timeout', 'notify_failed')
    main(argv[1])
