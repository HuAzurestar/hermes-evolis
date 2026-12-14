"""External wakes exercise Hermes's attach CLI shape and a real loopback WebSocket."""

# ruff: noqa: PT009, PT027 - unittest suite

import json
import os
import sqlite3
import subprocess
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from threading import Event, Thread
from typing import Any
from unittest.mock import patch

from websockets.sync.server import serve
from websockets.typing import Subprotocol

from evolis.adapters.hermes import external_wake_cli as wake
from evolis.adapters.hermes import gateway_bridge as bridge
from evolis.adapters.hermes.external_await import ExternalAwait
from evolis.core.config import legacy_env
from evolis.core.session_binding import SessionBinding

SID = '20261129_121314_a012bc'
OTHER = '20261129_121315_b012cd'
LOCAL_ID = 'local-' + 'ab' * 32
MESSAGE = '[Evolis continuation:' + 'a' * 32 + ']'
PROMPT = '5' * 32
INSTANCE = '8' * 32
EPOCH = 2
GENERATION = 4
PROTOCOL = 'hermes-gateway-v1'
FAKE_TICKET = 'test-only-ticket'
SENSITIVE = 'test-only-command-secret'


@unittest.skipUnless(bridge.fcntl is not None and hasattr(os, 'O_NOFOLLOW'), 'requires POSIX file locks')
class ExternalWakeCliTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.home = self.root / 'profiles' / 'tester'
        self.home.mkdir(parents=True)
        self.make_db(self.home, SID)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.launcher = self.bin / 'hermes'
        self.launcher.write_text(
            '#!/bin/sh\n'
            '[ "$#" = 5 ] && [ "$1" = --profile ] && [ "$3" = gateway ] &&\n'
            '[ "$4" = attach ] && [ "$5" = --json ] || exit 15\n'
            'printf "%s\\n" "$2" > "$HERMES_HOME/seen-profile"\n'
            '/bin/cat "$HERMES_HOME/attach.json"\n', encoding='utf-8')
        self.launcher.chmod(0o700)
        env = {wake.OPT_IN: '1', 'PATH': str(self.bin)}
        environment = patch.dict(os.environ, env, clear=True)  # noqa: TID251 - simulate launcher env
        self.env = environment.start()
        self.addCleanup(environment.stop)
        self.calls = []
        self.pending = False
        self.acknowledged = True
        self.generation = GENERATION
        self.reply_session = None
        self.drop_method = None
        self.missing_method = None
        self.expected_choice = 'once'
        self.entered: Event | None = None
        self.release = Event()
        self.server = serve(self.handle, '127.0.0.1', 0, subprotocols=[Subprotocol(PROTOCOL)])
        thread = Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.server.shutdown)
        self.origin = 'http://127.0.0.1:' + str(self.server.socket.getsockname()[1])
        self.descriptor: dict[str, Any] = dict(state='ready', protocol=PROTOCOL, ticket=FAKE_TICKET,
                               protocols=[PROTOCOL, 'hermes-gateway-ticket.' + FAKE_TICKET],
                               endpoint=self.endpoint(self.home), url='ws' + self.origin[4:] + '/api/ws')
        self.write_descriptor()
        self.gateway = bridge.GatewayBridge(self.home)

    def endpoint(self, home):
        return dict(profile_id=str(home), instance_id=INSTANCE, authority_epoch=EPOCH,
                    runtime_protocol=1, api_origin=self.origin)

    def write_descriptor(self, home=None, **override):
        path = (home or self.home) / 'attach.json'
        path.write_text(json.dumps(self.descriptor | override), encoding='utf-8')

    @staticmethod
    def make_db(home, session_id, source='cli', end_reason=None, *, chat_id=None, parent=None):  # noqa: PLR0913
        with closing(sqlite3.connect(home / 'state.db')) as conn, conn:
            conn.execute('''CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY, source TEXT, end_reason TEXT, title TEXT, chat_id TEXT, parent_session_id TEXT
            )''')
            conn.execute('INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?)',
                         (session_id, source, end_reason, SID, chat_id, parent))

    def handle(self, ws):
        self.assertEqual(ws.request.path, '/api/ws')
        self.assertEqual(ws.request.headers['Sec-WebSocket-Protocol'],
                         f'{PROTOCOL}, hermes-gateway-ticket.{FAKE_TICKET}')
        for payload in ws:
            request = json.loads(payload)
            method, params = request['method'], request['params']
            self.calls.append((method, params))
            if method == self.drop_method:
                ws.close()
                return
            # Responses and even colliding server-request IDs can arrive interleaved.
            ws.send(json.dumps(dict(jsonrpc='2.0', id=request['id'], method='sudo.request', params={})))
            response: dict[str, Any] = dict(jsonrpc='2.0', id=request['id'])
            if method == self.missing_method:
                response['error'] = dict(code=4001, message=SENSITIVE, data=dict(reason='not_found'))
            else:
                response['result'] = self.respond(method, params)
            ws.send(json.dumps(response))

    def respond(self, method, params):
        sid = params['session_id']
        info = dict(profile_id=self.descriptor['endpoint']['profile_id'], source='cli', model=SENSITIVE)
        approval = dict(request_id=PROMPT, command=SENSITIVE, description=SENSITIVE, choices=['once', 'deny', 'always'])
        if method == 'session.info':
            return info
        if method == 'session.resume':
            session = self.reply_session or sid
            prompts = [dict(kind='approval', prompt_id=PROMPT, execution_generation=GENERATION,
                            choices=['once', 'deny'], command=SENSITIVE)] if self.pending else []
            return dict(session_id=session, stored_session_id=session, subscription_id='sub',
                        authority_epoch=EPOCH, info=info, execution_generation=self.generation,
                        running=self.pending, prompts=prompts)
        if method == 'approval.pending':
            return dict(approvals=[approval] if self.pending else [])
        if method == 'approval.received':
            return dict(acknowledged=self.acknowledged and self.pending and params['request_id'] == PROMPT)
        if method == 'approval.respond':
            self.assertEqual(params, dict(session_id=sid, prompt_id=PROMPT, execution_generation=GENERATION,
                                          choice=self.expected_choice))
            self.pending = False
            return dict(status='resolved', prompt_id=PROMPT)
        if method in ('prompt.submit', 'prompt.receipt'):
            if method == 'prompt.submit' and self.entered is not None:
                self.entered.set()
                self.assertTrue(self.release.wait(3))
            return dict(admission_id='admitted', authority_epoch=EPOCH, status='queued',
                        ref=dict(profile_id=info['profile_id'], session_id=sid))
        raise AssertionError(f'unexpected fake owner method {method}')

    def resume(self, session_id: str | None = SID, message=MESSAGE, home=None):
        return wake.resume_local_session(self.home if home is None else home, session_id, message)

    def approve(self, **override):
        facts = dict(request_id=PROMPT, authority_epoch=EPOCH, instance_id=INSTANCE, choice='once') | override
        return self.gateway.respond_approval(SID, **facts)

    def test_gateway_admission_is_scheduled_before_consumption(self):
        binding = {'session_id': SID, 'session_key': ''}
        snapshot = {'run_id': 'unused', 'control': {'binding': binding, 'session_ended': {'local_wake': True}}}
        service = SessionBinding(self.home)
        worker = ExternalAwait(service, lambda *_: self.fail('detached wake used native delivery'), lambda: True,
                               resume=wake.resume_local_session)
        with patch.object(service.store, 'read', return_value=snapshot) as read:
            outcome = worker._deliver_external(snapshot, binding, MESSAGE[21:-1], MESSAGE, lambda row: row is snapshot)
        self.assertEqual(outcome, (True, 'cli_resume', 'gateway_admitted'))
        self.assertEqual(read.call_count, 2)  # Before attach and again after resume, before submit.
        self.assertEqual([method for method, _ in self.calls].count('prompt.submit'), 1)

    def test_fence_denial_never_sends_gateway_approval_response(self):
        self.pending = True

        def superseded():
            raise bridge.GatewayBridgeError('refused', 'binding_superseded')

        self.gateway = bridge.GatewayBridge(self.home, approval_fence=superseded)
        self.assertEqual(self.approve().get('reason'), 'binding_superseded')
        self.assertNotIn('approval.respond', [method for method, _ in self.calls])

    def test_managed_yolo_does_not_override_manual_or_unknown_mode(self):
        self.assertFalse(wake.managed_yolo(self.home))
        cfg = self.home / 'config.yaml'
        for mode, allowed in [('manual', False), ('smart', True), ('off', True), ('typo', False)]:
            cfg.write_text(f'approvals: {{mode: {mode}}}\n', encoding='utf-8')
            self.assertEqual(wake.managed_yolo(self.home), allowed)

    def test_off_unless_explicit_and_does_not_touch_state(self):
        for value in (None, '', 'true', '0', 'yes', ' 1'):
            with self.subTest(value=value):
                if value is None:
                    self.env.pop(wake.OPT_IN, None)
                else:
                    self.env[wake.OPT_IN] = value
                self.assertEqual(self.resume(), {'status': 'disabled', 'reason': 'disabled'})
        self.assertFalse((self.home / bridge._STATE_DIR).exists())
        self.assertFalse((self.home / 'seen-profile').exists())

    def test_actual_attach_and_socket_admission_for_exact_profile(self):
        self.env.update(HERMES_HOME=str(self.root), HERMES_TUI_GATEWAY_URL='ws://remote.invalid',
                        http_proxy='http://invalid.invalid:1', HERMES_YOLO='1', PYTHONPATH='/untrusted',
                        OPENAI_API_KEY=SENSITIVE)
        with patch.object(bridge.subprocess, 'run', wraps=subprocess.run) as run:
            self.assertEqual(self.resume(), dict(status='scheduled', reason='gateway_admitted'))
        argv = [str(self.launcher), '--profile', 'tester', 'gateway', 'attach', '--json']
        self.assertEqual(run.call_args.args[0], argv)
        self.assertEqual(run.call_args.kwargs['env'], {'HERMES_HOME': str(self.home), 'PATH': str(self.bin)})
        self.assertEqual(run.call_args.kwargs['input'], b'')
        self.assertFalse(run.call_args.kwargs['shell'])
        self.assertEqual((self.home / 'seen-profile').read_text(), 'tester\n')
        self.assertEqual(self.calls[0], ('session.resume', dict(session_id=SID, omit_messages=True)))
        method, submit = self.calls[1]
        self.assertEqual(method, 'prompt.submit')
        self.assertEqual(set(submit), {'session_id', 'text', 'submission_id'})
        self.assertEqual(submit['text'], MESSAGE)
        self.assertNotIn(MESSAGE, submit['submission_id'])
        self.assertEqual(self.calls[2], ('prompt.receipt', dict(session_id=SID, admission_id='admitted')))
        lock_file = self.home / bridge._STATE_DIR / SID
        lock_file.write_bytes(bridge._TIMESTAMP.pack(1))
        self.assertEqual(self.resume()['status'], 'scheduled')
        self.assertEqual(self.calls[4][1]['submission_id'], submit['submission_id'])

    def test_default_profile_is_explicit(self):
        self.make_db(self.root, SID)
        self.descriptor['endpoint'] = self.endpoint(self.root)
        self.write_descriptor(self.root)
        self.assertEqual(self.resume(home=self.root)['status'], 'scheduled')
        self.assertEqual((self.root / 'seen-profile').read_text(), 'default\n')

    def test_gateway_absence_is_degraded_not_session_dead(self):
        with patch.object(bridge.subprocess, 'run', return_value=subprocess.CompletedProcess(
            [], 5, b'{"state":"absent","endpoint":null}', b'')):
            self.assertEqual(self.gateway.session_info(SID), dict(status='degraded', reason='gateway_absent'))
        with patch.object(bridge.subprocess, 'run', side_effect=subprocess.TimeoutExpired(['hidden'], 1)):
            self.assertEqual(self.gateway.session_info(SID), dict(status='degraded', reason='attach_unavailable'))
        self.write_descriptor(state='starting')
        self.assertEqual(self.gateway.session_info(SID), dict(status='degraded', reason='gateway_not_ready'))
        self.write_descriptor(state='draining', reason_code='restart_wait')
        self.assertEqual(self.gateway.session_info(SID), dict(status='degraded', reason='gateway_draining'))
        self.assertEqual(self.resume(), dict(status='degraded', reason='gateway_draining'))
        self.assertEqual(self.calls, [('session.info', dict(session_id=SID))])
        self.write_descriptor()
        with patch.object(bridge, 'connect', side_effect=ConnectionRefusedError(SENSITIVE)):
            self.assertEqual(self.gateway.session_info(SID), dict(status='degraded', reason='gateway_connect_failed'))

    def test_rejects_foreign_profile_and_nonlocal_or_ambiguous_urls_before_dial(self):
        alternatives = [dict(endpoint=self.endpoint(self.root)), dict(url='ws://10.1.1.1:55/api/ws'),
                        dict(url=self.descriptor['url'] + '?ticket=not-a-ticket'),
                        dict(url='ws://user@127.0.0.1:55/api/ws'),
                        dict(url='ws://localhost:55/api/ws'),
                        dict(protocols=[PROTOCOL, 'hermes-gateway-ticket.wrong'])]
        with patch.object(bridge, 'connect') as connect:
            for item in alternatives:
                with self.subTest(item=item):
                    self.write_descriptor(**item)
                    self.assertEqual(self.gateway.session_info(SID)['status'], 'degraded')
            connect.assert_not_called()

    def test_refuses_remapped_resume_before_submit(self):
        self.reply_session = OTHER
        self.assertEqual(self.resume(), dict(status='refused', reason='session_identity_changed'))
        self.assertEqual([m for m, _ in self.calls], ['session.resume'])

    def test_session_info_and_approvals_are_strict_redacted_reads(self):
        self.pending = True
        self.assertEqual(self.gateway.session_info(SID), dict(status='ready', reason='gateway_session_verified'))
        self.assertEqual(self.gateway.pending_approvals(SID), dict(status='ready', approvals=[
            dict(request_id=PROMPT, choices=['once', 'always', 'deny'], authority_epoch=EPOCH, instance_id=INSTANCE)]))
        self.assertEqual([m for m, _ in self.calls], ['session.info', 'approval.pending'])
        self.assertFalse((self.home / bridge._STATE_DIR).exists())

    def test_cold_approval_queue_is_not_evidence_that_session_is_dead(self):
        self.missing_method = 'approval.pending'
        self.assertEqual(self.gateway.pending_approvals(SID), dict(status='ready', approvals=[]))
        self.missing_method = 'session.info'
        self.assertEqual(self.gateway.session_info(SID), dict(status='dead', reason='session_not_found'))

    def test_query_reads_fresh_scoped_lease_and_closed_session_never_resumes(self):
        holder = f'pid={os.getpid()}:turn=private-turn'
        expires = time.time() + 60
        with closing(sqlite3.connect(self.home / 'state.db')) as conn, conn:
            conn.execute('CREATE TABLE session_turn_leases (conversation_id TEXT PRIMARY KEY, holder TEXT, expires_at REAL)')
            conn.execute('INSERT INTO session_turn_leases VALUES (?, ?, ?)', (OTHER, holder, expires))
            conn.execute('INSERT INTO session_turn_leases VALUES (?, ?, ?)', (SID, holder, 0))
        self.assertNotIn('lease_id', self.gateway.session_info(SID))
        with closing(sqlite3.connect(self.home / 'state.db')) as conn, conn:
            conn.execute('UPDATE session_turn_leases SET expires_at=? WHERE conversation_id=?', (expires, SID))
        result = self.gateway.session_info(SID)
        self.assertEqual(result['lease_expires_at'], expires)
        self.assertNotIn(holder, json.dumps(result))
        with closing(sqlite3.connect(self.home / 'state.db')) as conn, conn:
            conn.execute('UPDATE sessions SET end_reason=? WHERE id=?', ('cli_close', SID))
        self.assertEqual(self.resume(), dict(status='dead', reason='session_closed'))
        self.assertFalse(any(method == 'session.resume' for method, _ in self.calls))

    def test_explicit_deny_uses_only_the_exact_named_prompt(self):
        self.pending = True
        self.expected_choice = 'deny'
        self.assertEqual(self.approve(choice='deny'), dict(status='resolved', reason='gateway_approval_resolved'))

    def test_one_explicit_approval_with_recheck_ack_and_readback(self):
        self.pending = True
        self.assertEqual(self.approve(), dict(status='resolved', reason='gateway_approval_resolved'))
        self.assertEqual([m for m, _ in self.calls], ['approval.pending', 'session.resume', 'approval.received',
                                                     'approval.respond', 'approval.pending'])
        self.assertEqual(self.approve(), dict(status='refused', reason='stale_approval'))

    def test_approval_fails_closed_for_stale_owner_prompt_generation_or_ack(self):
        self.pending = True
        for override in (dict(authority_epoch=EPOCH + 1), dict(instance_id='0' * 32), dict(request_id='4' * 32)):
            self.assertEqual(self.approve(**override), dict(status='refused', reason='stale_approval'))
        self.generation += 1
        self.assertEqual(self.approve(), dict(status='refused', reason='stale_approval'))
        self.generation = GENERATION
        self.acknowledged = False
        self.assertEqual(self.approve(), dict(status='refused', reason='stale_approval'))
        for choice in ('', True, None, 'all'):
            self.assertEqual(self.approve(choice=choice)['reason'], 'invalid_approval_choice')
        self.assertNotIn('approval.respond', [m for m, _ in self.calls])

    def test_disconnect_after_send_is_uncertain_no_replay_and_wake_rate_limited(self):
        self.drop_method = 'prompt.submit'
        self.assertEqual(self.resume(), dict(status='uncertain', reason='gateway_write_unconfirmed'))
        self.assertEqual(self.resume()['reason'], 'cooldown')
        self.assertEqual([m for m, _ in self.calls], ['session.resume', 'prompt.submit'])
        self.drop_method = 'approval.respond'
        self.pending = True
        self.assertEqual(self.approve(), dict(status='uncertain', reason='gateway_write_unconfirmed'))
        self.assertEqual([m for m, _ in self.calls].count('approval.respond'), 1)

    def test_failed_receipt_verification_does_not_claim_delivery(self):
        self.drop_method = 'prompt.receipt'
        self.assertEqual(self.resume(), dict(status='uncertain', reason='gateway_admission_unconfirmed'))
        self.assertEqual(self.resume()['reason'], 'cooldown')

    def test_lease_serializes_wake_and_response(self):
        self.entered, self.release = Event(), Event()
        outcomes = []
        worker = Thread(target=lambda: outcomes.append(self.resume()))
        worker.start()
        try:
            self.assertTrue(self.entered.wait(3))
            self.assertEqual(self.resume()['reason'], 'busy')
            self.assertEqual(self.approve()['reason'], 'busy')
            with self.assertRaisesRegex(bridge.GatewayBridgeError, 'busy'), self.gateway.lease(SID):
                self.fail('lease taken twice')
        finally:
            self.release.set()
            worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(outcomes, [dict(status='scheduled', reason='gateway_admitted')])
        with self.gateway.lease(SID):
            self.assertEqual(self.approve()['reason'], 'busy')

    def test_pinned_profile_policy_honors_legacy_override_and_never_reads_dotenv(self):
        self.env.pop(wake.OPT_IN)
        (self.home / '.env').write_text(f'{wake.OPT_IN}=1\n', encoding='utf-8')
        binding = SessionBinding(self.home)
        worker = ExternalAwait(binding, None, lambda: True)
        self.assertEqual(worker.resume(self.home, SID, MESSAGE)['status'], 'disabled')
        (self.home / 'evolis.yaml').write_text('allow_local_cli_wake: true\n', encoding='utf-8')
        self.env[wake.OPT_IN] = '0'
        binding.config.reload()
        with patch.object(legacy_env, '_wake_warned', Event()), self.assertLogs(legacy_env.__name__) as log:
            for _ in range(2):
                self.assertEqual(worker.resume(self.home, SID, MESSAGE)['status'], 'disabled')
        self.assertEqual(len(log.records), 1)
        self.assertNotIn(MESSAGE, log.output[0])
        self.assertFalse(self.calls)
        self.env.pop(wake.OPT_IN)
        binding.config.reload()
        self.assertEqual(worker.resume(self.home, SID, MESSAGE)['status'], 'scheduled')
        self.assertEqual(self.calls[1][1]['text'], MESSAGE)

    def test_canonical_local_ids_resume_exactly_for_tui_and_local_sources(self):
        for source, session_id in (('tui', LOCAL_ID), ('local', 'local-' + 'cd' * 32)):
            with self.subTest(source=source):
                self.make_db(self.home, session_id, source, chat_id=session_id)
                self.assertEqual(self.resume(session_id)['status'], 'scheduled')
                self.assertEqual(self.calls[-1][1]['session_id'], session_id)

    def test_orphaned_main_with_workers_verifies_and_resumes_only_the_owner(self):
        self.make_db(self.home, LOCAL_ID, 'local', 'ws_orphan_reap', chat_id=LOCAL_ID)
        self.make_db(self.home, OTHER, 'subagent', 'completed', parent=LOCAL_ID)
        self.assertEqual(self.gateway.session_info(LOCAL_ID)['status'], 'ready')
        worker = 'local-' + 'cd' * 32
        self.make_db(self.home, worker, 'subagent', parent=LOCAL_ID)
        self.assertEqual(self.resume(worker)['reason'], 'session_not_local')
        self.assertEqual(self.resume(LOCAL_ID)['status'], 'scheduled')
        self.assertEqual(self.resume(LOCAL_ID)['reason'], 'cooldown')
        self.assertEqual([method for method, _ in self.calls],
                         ['session.info', 'session.resume', 'prompt.submit', 'prompt.receipt'])
        self.assertTrue(all(params['session_id'] == LOCAL_ID for _, params in self.calls))

    def test_worker_does_not_override_gateway_identity_checks(self):
        self.make_db(self.home, OTHER, 'subagent', parent=SID)
        respond = self.respond

        def mismatch(method, params):
            reply: dict[str, Any] = dict(respond(method, params))
            if method == 'session.info':
                reply['source'] = 'telegram'
            else:
                reply['info']['profile_id'] = str(self.root)
            return reply

        with patch.object(self, 'respond', mismatch):
            self.assertEqual(self.gateway.session_info(SID)['reason'], 'session_identity_changed')
            self.assertEqual(self.resume()['reason'], 'session_identity_changed')
        self.assertEqual([method for method, _ in self.calls], ['session.info', 'session.resume'])

    def test_refuses_canonical_owner_remapping_and_history_redirect(self):
        child = 'local-' + 'cd' * 32
        self.make_db(self.home, LOCAL_ID, 'tui', chat_id=LOCAL_ID)
        self.make_db(self.home, child, 'local', chat_id=LOCAL_ID, parent=LOCAL_ID)
        with patch.object(bridge.subprocess, 'run') as run:
            self.assertEqual(self.resume(child)['status'], 'not_local')
            self.assertEqual(self.resume(LOCAL_ID)['status'], 'not_local')
            run.assert_not_called()

    def test_unsafe_identifier_and_arbitrary_prompt_refused_before_lookup(self):
        with patch.object(wake, 'local_gateway_profile') as profile:
            for session in ('latest', 'unknown', '--profile=other', '../x', SID[:-1], SID + '\n',
                            LOCAL_ID[:22], LOCAL_ID[:-1], LOCAL_ID + 'a', None):
                with self.subTest(session=session):
                    self.assertEqual(self.resume(session)['reason'], 'invalid_session_id')
            for text in (MESSAGE + '\n--yolo', '$(touch sentinel)', '/new', 'plain text'):
                self.assertEqual(self.resume(message=text)['reason'], 'invalid_wake_token')
            profile.assert_not_called()

    def test_profile_requires_exact_local_row_not_title_or_remote_source(self):
        with closing(sqlite3.connect(self.home / 'state.db')) as conn, conn:
            conn.execute('DELETE FROM sessions')
        self.make_db(self.home, OTHER)  # Title is SID, but this row belongs to OTHER.
        self.make_db(self.root, SID)  # Exact SID exists only in a different profile.
        with patch.object(bridge.subprocess, 'run') as run:
            self.assertEqual(self.resume()['reason'], 'session_not_local')
            for source, reason in [('telegram', None), ('cli', 'compression'), ('tool', None)]:
                with self.subTest(source=source, end_reason=reason):
                    with closing(sqlite3.connect(self.home / 'state.db')) as conn, conn:
                        conn.execute('DELETE FROM sessions WHERE id = ?', (SID,))
                    self.make_db(self.home, SID, source, reason)
                    self.assertEqual(self.resume()['reason'], 'session_not_local')
            run.assert_not_called()

    def test_refuses_profile_alias_overlay_and_tombstone(self):
        alias = self.home.with_name('alias')
        alias.symlink_to(self.home, target_is_directory=True)
        self.assertEqual(self.resume(home=alias)['reason'], 'invalid_profile')
        lock = self.home / 'gateway.lock'
        lock.symlink_to(self.root / 'gateway.lock')
        self.assertEqual(self.resume()['reason'], 'invalid_profile')
        lock.unlink()
        marker = self.home.parent / '.deleted' / self.home.name
        marker.parent.mkdir()
        marker.touch()
        self.assertEqual(self.resume()['reason'], 'invalid_profile')

    def test_does_not_follow_database_or_lock_symlinks(self):
        self.make_db(self.root, SID)
        db = self.home / 'state.db'
        db.unlink()
        db.symlink_to(self.root / 'state.db')
        self.assertEqual(self.resume()['reason'], 'session_not_local')
        db.unlink()
        self.make_db(self.home, SID)
        with self.gateway.lease(SID):
            pass
        lock = self.home / bridge._STATE_DIR / SID
        lock.unlink()
        lock.symlink_to(db)
        with patch.object(bridge.subprocess, 'run') as run:
            self.assertEqual(self.resume()['status'], 'degraded')
            run.assert_not_called()

    def test_missing_database_is_not_created(self):
        db = self.home / 'state.db'
        db.unlink()
        self.assertEqual(self.resume()['status'], 'degraded')
        self.assertFalse(db.exists())

    def test_untrusted_launcher_refused(self):
        self.launcher.chmod(0o777)
        self.assertEqual(self.resume()['reason'], 'cli_unavailable')
        self.launcher.chmod(0o700)
        self.env['PATH'] = f'.{os.pathsep}relative{os.pathsep}'
        self.assertEqual(self.resume()['reason'], 'cli_unavailable')
