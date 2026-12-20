"""Desktop alias, stale ownership, admission and current delivery projection."""
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import Mock, patch

import test_clarify_continuation as clarify
import test_external_wake_cli as wire

from evolis.adapters.hermes.clarify_wake import WakeRetry
from evolis.adapters.hermes.external_await import ExternalAwait
from evolis.adapters.hermes.external_wake_cli import wake_guard
from evolis.core.continuation import pending_clarify_wake
from evolis.surfaces.dashboard_api.read_run_wake import current_wake_diagnostics, run_wake_status


@unittest.skipUnless(wire.bridge.fcntl is not None, 'requires local POSIX wake locks')
class DesktopIdentityTests(unittest.TestCase):
    def setUp(self):
        host = self.host = wire.ExternalWakeCliTests()
        self.addCleanup(host.doCleanups)
        host.setUp()
        host.make_db(host.home, wire.LOCAL_ID, 'local', 'ws_orphan_reap', chat_id=wire.LOCAL_ID)
        host.make_db(host.home, wire.OTHER, 'subagent', parent=wire.LOCAL_ID)
        with closing(sqlite3.connect(host.home / 'state.db')) as db, db:
            db.execute('ALTER TABLE sessions ADD COLUMN created_source TEXT')
            db.execute('ALTER TABLE sessions ADD COLUMN model_config TEXT')
            db.execute('UPDATE sessions SET created_source=? WHERE id=?', ('desktop', wire.LOCAL_ID))
            db.execute('UPDATE sessions SET created_source=? WHERE id=?', ('subagent', wire.OTHER))
        respond = host.respond
        self.source = 'gui'
        self.profile = str(host.home)
        self.overrides = {}

        def answer(method, params):
            result = dict(respond(method, params))
            if method in ('session.info', 'session.resume'):
                info = result.get('info', result)
                if isinstance(info, dict):
                    info.update(source=self.source, profile_id=self.profile)
            if method == 'session.resume':
                result.update(self.overrides)
            return result
        context = patch.object(host, 'respond', answer)
        context.start()
        self.addCleanup(context.stop)

    def row(self, label='local', provenance='desktop', end='ws_orphan_reap', markers=None):
        with closing(sqlite3.connect(self.host.home / 'state.db')) as db, db:
            db.execute('UPDATE sessions SET source=?, created_source=?, end_reason=?, model_config=? WHERE id=?',
                       (label, provenance, end, markers, wire.LOCAL_ID))

    def test_desktop_alias_both_sides_of_peer_refresh_with_worker(self):
        for label in ('gui', 'local', 'desktop'):
            self.row(label)
            if self.host.gateway.session_info(wire.LOCAL_ID)['status'] != 'ready':
                self.fail(label)
        if self.host.resume(wire.OTHER)['status'] != 'not_local':
            self.fail('child became a wake target')
        if self.host.resume(wire.LOCAL_ID)['reason'] != 'gateway_admitted':
            self.fail('confirmed Desktop owner refused')

    def test_untrusted_provenance_closed_lineage_and_other_profile(self):
        for values in [{'provenance': 'cli'}, {'provenance': None}, {'label': 'gui', 'provenance': 'telegram'},
                       {'end': 'session_reset'}, {'end': 'compression'}, {'end': 'cancelled'},
                       {'end': 'unknown'}, {'markers': '{"_chat_adopted": true}'}]:
            self.row(**values)
            if (self.host.gateway.session_info(wire.LOCAL_ID)['status'] == 'ready'
                    or self.host.resume(wire.LOCAL_ID)['status'] == 'scheduled'):
                self.fail(str(values))
        self.row()
        self.profile = str(self.host.root)
        for result in (self.host.gateway.session_info(wire.LOCAL_ID), self.host.resume(wire.LOCAL_ID)):
            if result.get('reason') != 'profile_mismatch':
                self.fail(str(result))
        if any(m == 'prompt.submit' for m, _ in self.host.calls):
            self.fail('identity mismatch reached submission')

    def test_missing_desktop_on_resume_retains_reason_and_retry_until_consumed(self):
        host = self.host
        host.missing_method = 'session.resume'
        outcome = host.resume(wire.LOCAL_ID)
        if [method for method, _ in host.calls] != ['session.resume']:
            self.fail('missing session reached submission')

        # Feed the wire result into a disposable detached Run's durable retry path.
        delivery = DetachedDeliveryTests()
        self.addCleanup(delivery.doCleanups)
        delivery.setUp()
        case = delivery.case
        delivery.resume.return_value = outcome
        delivery.state.enqueue(delivery.snap, delivery.offer['delivery_id'], 'cli_resume')
        delivery.owner.retry_clarify(delivery.retry, delivery.snap)
        status = run_wake_status(case.root, case.read())
        report = current_wake_diagnostics(case.root, case.read()) or {}
        attempt = report['current_attempt']
        if not status or (status.state, status.reason) != ('rejected', 'session_not_found'):
            self.fail(str(status))
        if not status.retry_at or attempt['failure_stage'] != 'resume' or report['retry_at'] <= attempt['at']:
            self.fail('missing bounded resume diagnostics')
        if wire.SENSITIVE in str(report) or delivery.offer['delivery_id'] in str(report):
            self.fail('private Gateway response or delivery marker disclosed')

        # A restored target is not retried before backoff or after admission.
        host.missing_method = None
        delivery.resume.side_effect = lambda *_: host.resume(wire.LOCAL_ID, delivery.message)
        delivery.owner.retry_clarify(delivery.retry, case.read())
        delivery.resume.assert_called_once()
        delivery.state.clock = lambda: report['retry_at'] + 1
        delivery.owner.retry_clarify(delivery.retry, case.read())
        delivery.owner.retry_clarify(delivery.retry, case.read())
        if [method for method, _ in host.calls].count('prompt.submit') != 1:
            self.fail('expected a single submission on recovery')
        first = case.cont.consume(case.caller, 'recovered', delivery.message)
        replay = case.cont.consume(case.caller, 'duplicate', delivery.message)
        if 'context' not in first or replay.get('action') != 'block':
            self.fail('expected one accepted turn and one blocked replay')
        delivery.owner.register_wake_handler('clarify', lambda s, d: delivery.owner.retry_clarify(delivery.retry, s, d))
        delivery.owner.sweep()
        events = [e['kind'] for e in case.observed() if e.get('delivery_id') == delivery.offer['delivery_id']]
        if delivery.state.requests() or sorted(events) != ['delivery_accepted', 'delivery_consumed']:
            self.fail('delivery not settled exactly once')

    def test_invalid_mount_or_owner_change_after_resume_never_submits(self):
        for flags in [{'authority_epoch': True}, {'subscription_id': ' '}, {'stored_session_id': wire.SID}]:
            self.overrides = flags
            if self.host.resume(wire.LOCAL_ID)['status'] != 'refused':
                self.fail(str(flags))
        self.overrides = {}
        with wake_guard(lambda: False):
            if self.host.resume(wire.LOCAL_ID)['reason'] != 'superseded':
                self.fail('revoked intent sent')
        if any(m == 'prompt.submit' for m, _ in self.host.calls):
            self.fail('stale owner reached submission')
        if self.host.resume(wire.LOCAL_ID)['status'] != 'scheduled':
            self.fail('refusal spent cooldown')


class DetachedDeliveryTests(unittest.TestCase):
    def setUp(self):
        case = self.case = clarify.ClarifyContinuationTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.message = case.publish()
        case.binding.finalize_session(case.caller.session_id, reason='ws_orphan_reap')
        self.snap = case.read()
        self.offer = pending_clarify_wake(self.snap, ()) or {}
        self.resume = Mock(return_value={'status': 'scheduled', 'reason': 'gateway_admitted'})
        self.retry = WakeRetry(case.binding, pending=pending_clarify_wake, deliver=case.deliver,
                               available=lambda: True, resume=self.resume)
        self.owner = ExternalAwait(case.binding, case.deliver, lambda: True)
        self.state = self.owner.wake_state

    def test_receipt_precedes_telemetry_and_survives_restart(self):
        with patch.object(self.state, 'record', side_effect=OSError('telemetry unavailable')):
            try:
                self.owner.retry_clarify(self.retry, self.snap)
            except OSError as error:
                if str(error) != 'telemetry unavailable':
                    raise
            else:
                self.fail('missing telemetry failure')
        owner = ExternalAwait(self.case.binding, self.case.deliver, lambda: True)
        owner.retry_clarify(self.retry, self.snap)
        self.resume.assert_called_once()
        self.case.deliver.assert_not_called()
        status = run_wake_status(self.case.root, self.snap)
        if not status or status.state != 'scheduled':
            self.fail('acceptance must be visible, without implying consumption')

    def test_real_transport_facts_not_old_scope_drive_backoff(self):
        self.resume.return_value = {'status': 'refused', 'reason': 'gateway_connect_failed'}
        self.owner.retry_clarify(self.retry, self.snap)
        status = run_wake_status(self.case.root, self.snap)
        if not status or status.state != 'backoff' or not status.retry_at or status.reason != 'gateway_connect_failed':
            self.fail(str(status))
        did = self.offer['delivery_id']
        report = current_wake_diagnostics(self.case.root, self.snap) or {}
        attempt = report['current_attempt']
        if attempt['failure_stage'] != 'attach' or not attempt['at'] or not report['retry_at']:
            self.fail('incomplete transport projection')
        if did in status.model_dump_json() or did in str(report):
            self.fail('private delivery ID disclosed')
        facts = self.state.attempt(self.case.run_id, did, 'cli_resume')
        for change in [{'revision': self.snap['revision'] + 1}, {'claim_id': 'stale'}, {'binding_id': 'foreign'}]:
            self.state.record(self.case.run_id, did, 'cli_resume', {**facts, **change})
            current = run_wake_status(self.case.root, self.snap)
            if not current or current.state != 'pending' or current.reason:
                self.fail(str(current))
        self.state.record(self.case.run_id, did, 'cli_resume', {**facts, 'reason': 'desktop_origin_mismatch'})
        current = run_wake_status(self.case.root, self.snap)
        if not current or current.state != 'rejected' or current.reason != 'desktop_origin_mismatch':
            self.fail(str(current))

    def test_cancel_and_obsolete_claim_do_not_deliver_or_create_read_state(self):
        for key in ('cancel', 'claim', 'stop'):
            snap = self.case.read()
            control = snap['control']
            if key == 'cancel':
                control['execution_allowed'] = False
            elif key == 'claim':
                control['claims']['intake']['claim_id'] = 'replacement'
            else:
                control['stop_revision'] = snap['revision']
            if self.owner.retry_clarify(self.retry, snap) or run_wake_status(self.case.root, snap):
                self.fail(key)
        self.resume.assert_not_called()
        self.case.deliver.assert_not_called()
        run_wake_status(self.case.root, self.snap)
        if self.state.path.exists():
            self.fail('GET created a wake database')

    def test_consumption_before_backoff_expires_clears_queue(self):
        self.state.enqueue(self.snap, self.offer['delivery_id'], 'cli_resume')
        self.resume.return_value = {'status': 'refused', 'reason': 'gateway_connect_failed'}
        self.owner.retry_clarify(self.retry, self.snap)
        case = self.case
        caller = clarify.Caller(case.caller.session_id, 'agent:main:local:dm:original')
        case.cont.consume(caller, 'manual-turn', self.message)
        self.state.drain(case.store, {'clarify': lambda s, d: self.owner.retry_clarify(self.retry, s, d)},
                         self.owner.stopped)
        if self.state.requests() or len([x for x in case.observed() if x['kind'] == 'delivery_consumed']) != 1:
            self.fail('wake still queued or consumed twice')
        self.resume.assert_called_once()
