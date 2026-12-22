"""Native Pack tool, intent, Q, restart, journal, wake and Checkout. No live provider."""

import json
from unittest.mock import Mock, patch

import test_train_actions_plan as fixture

from evolis.adapters.hermes.external_await import ExternalAwait
from evolis.connectors.github.ci_observer import GitHubReadError
from evolis.connectors.github.github_delivery import pack_dispatch
from evolis.core.await_engine import AwaitStore
from evolis.core.continuation import Continuation
from evolis.core.session_binding import ControlDenied
from evolis.core.task_tools import dispatch_task_tool
from evolis.storage.train_dispatch import DispatchIndex
from evolis.train import cancellation, gate, handoff, trigger
from evolis.train.graph import digest
from evolis.workflows.merge_train import dispatch

__all__: list[str] = []
_MAX_READ = 15


class PackAwaitTests(fixture.PlanFixture):
    with_triage = True

    def setUp(self):
        super().setUp()
        self.now = 100.0
        self.deliver = Mock(return_value=True)
        self.host = self.new_host()
        self.port = Mock()
        self.port.prepare.side_effect = self.prepare_grant
        self.port.dispatch.side_effect = self.send
        self.host.pack_dispatch = self.port
        self.configure()
        self.prepare(conflict=False)
        self.original = self.plan()['plan']
        self.trigger = self.original['trigger_id']
        repo = self.original['repository']
        self.response = dict(workflow_run_id=805, run_url=f'https://api.github.com/repos/{repo}/actions/runs/805',
                             html_url=f'https://github.com/{repo}/actions/runs/805')
        head = self.original['head_sha']
        self.run_data: dict = dict(id=805, run_attempt=1, workflow_id=78, head_sha=head,
                             head_branch='pack-' + self.trigger,
                             event='workflow_dispatch', path='.github/workflows/pack.yml',
                             created_at='1970-01-01T00:01:40Z',
                             display_title='Evolis Pack: ' + self.trigger, repository={'full_name': repo},
                             status='completed', conclusion='success')
        self.job = dict(id=812, run_id=805, run_attempt=1, head_sha=head, name='integration',
                        status='completed', conclusion='success')
        self.rows = dict(total_count=1, jobs=[self.job])
        self.protected = True
        self.port.get.side_effect = self.read_path
        self.commit = dict(sha=head, tree={'sha': self.original['tree_sha']})
        self.api = patch('evolis.train.pack_await.read_gh_bytes', side_effect=self.provider)
        self.reader = self.api.start()
        self.addCleanup(self.api.stop)

    def new_host(self):
        host = ExternalAwait(self.service, self.deliver, lambda: True, clock=lambda: self.now)
        self.addCleanup(host.close)
        return host

    def read_run(self):
        return self.service.store.read(self.key)

    def prepare_grant(self, plan, branch):
        return dict(trigger_id=plan['trigger_id'], branch=branch, head_sha=plan['head_sha'],
                    workflow_id=78, after_run_id=804)

    def send(self, plan, path, body, authorize):
        authorize()
        row = self.read_run()['decisions'][-1]
        if (row['kind'] != 'delivery_write_intent' or row['pack_scope']['trigger_id'] != self.trigger
                or plan != self.original or path != f"repos/{plan['repository']}/actions/workflows/78/dispatches"
                or body != dict(ref='pack-' + self.trigger, inputs={'trigger_id': self.trigger},
                                return_run_details=True)):
            self.fail('Sent before exact durable intent')
        return self.response

    def provider(self, args, budget):
        prefix = f"repos/{self.original['repository']}/"
        if (args[:-1] != ['api', '--hostname', 'github.com'] or not args[-1].startswith(prefix)
                or not 0 < budget <= _MAX_READ):
            self.fail(args)
        return json.dumps(self.read_path(args[-1].removeprefix(prefix))).encode()

    def read_path(self, key):
        branch = 'pack-' + self.trigger
        if key == 'branches/' + branch:
            return dict(name=branch, protected=self.protected, commit={'sha': self.commit['sha']})
        if key.startswith('git/ref/heads/'):
            name = key.removeprefix('git/ref/heads/')
            sha = {'develop': self.original['base_sha'], branch: self.original['head_sha']}[name]
            return dict(ref='refs/heads/' + name, object=dict(type='commit', sha=sha))
        data = {'actions/runs/805': self.run_data, 'actions/runs/805/attempts/1/jobs?per_page=100': self.rows,
                'git/commits/' + self.commit['sha']: self.commit}
        return data[key]

    def start_pack(self, **extra):
        args = dict(assembly_call_id=self.assembly['call_id'], **extra)
        return dispatch_task_tool(self.service, self.caller, trigger.TASK, trigger.START, args,
                                  external=self.host, turn_id='origin')

    def arm(self):
        reply = self.start_pack()
        if reply.get('task_state') != 'Q':
            self.fail(reply)
        receipt, op = self.read_run()['decisions'][-2:]
        if (receipt['call_id'] != reply['call_id'] or op['provider'] != trigger.PROVIDER
                or op['target']['source_id'] != self.trigger or op['operation_id'] != reply['operation_id']):
            self.fail('Missing atomic pin and Q')
        self.port.dispatch.assert_called_once()
        return op

    def consume(self):
        self.deliver.assert_called_once()
        token = self.deliver.call_args.args[0]
        wake = Continuation(self.service, self.deliver).consume(self.caller, 'wake', token)
        if not wake or trigger.TOOL not in wake['context'] or 'evolis_land_promote' in wake['context']:
            self.fail(wake)
        self.now += 100
        self.host.sweep()
        self.deliver.assert_called_once()
        if AwaitStore.for_profile(self.root).pending_wakes():
            self.fail('Wake was not handed off')

    def test_durable_first_attempt_restart_and_exact_gate_checkout(self):
        self.run_data.update(status='in_progress', conclusion=None)
        op = self.arm()
        self.host.sweep()
        journal = AwaitStore.for_profile(self.root)
        first = journal.read(op['operation_id'])
        self.host.close()
        self.host = self.new_host()
        self.now += 75
        self.host.sweep()
        self.deliver.assert_not_called()
        self.run_data.update(status='completed', conclusion='success')
        self.now += 21
        self.host.sweep()
        self.consume()
        state = journal.read(op['operation_id'])
        if state.started_at != first.started_at or not state.readback or state.readback.outcome != 'passed':
            self.fail(state)
        reply = self.gate()
        proof = reply['gate']
        self.check_tamper(proof)
        if (proof['status'] != 'passed' or proof['triage'] != 'no_ejection' or proof['dispatchable']
                or proof['pin']['actions_run_id'] != self.response['workflow_run_id']
                or proof['job_ids'] != {'integration': 812}):
            self.fail(proof)
        if self.gate()['gate'] != proof or not self.finish(reply):
            self.fail('Expected repeatable local readback and native Checkout')

        triage = self.diagnose(reply, green=True)
        self.complete_handoff(triage, proof)

    def open_handoff(self, triage):
        claim = self.checkout.submit(self.caller, handoff.TASK, 'claim')
        if not claim['accepted']:
            self.fail(claim)
        self.handoff_args = {'triage_call_id': triage['call_id']}
        self.index = DispatchIndex(self.fleet.storage.database)

    def local(self, tool, **extra):
        return dispatch_task_tool(self.service, self.caller, handoff.TASK, tool, {**self.handoff_args, **extra})

    def close_pack(self, receipt):
        return self.checkout.submit(self.caller, handoff.TASK, 'success', {'call_id': receipt['call_id']})

    def complete_handoff(self, triage, proof):
        self.open_handoff(triage)
        for wrong in ({'pack_id': self.key}, {'triage_call_id': triage['diagnosis']['gate_call_id']}):
            if 'error' not in self.local(handoff.WRITE, **wrong):
                self.fail('Handoff accepted caller-supplied facts')
        if 'error' not in self.local(handoff.READ):
            self.fail('Readback fabricated a missing manifest')
        write = self.local(handoff.WRITE)
        if write.get('ready') is not False or self.close_pack(write)['accepted']:
            self.fail(write)
        receipt = write['handoff']
        if self.local(handoff.WRITE).get('handoff') != receipt:
            self.fail('Replay changed the original handoff')
        read = self.local(handoff.READ)
        if read.get('handoff') != receipt or receipt['dispatchable'] or not read['ready']:
            self.fail(read)
        saved = self.index.pack(receipt['pack_id']) or {}
        body = {k: v for k, v in saved.items() if k not in {'run_id', 'revision', 'pack_id', 'manifest_digest'}}
        if (digest(body) != receipt['manifest_digest'] or receipt['pack_id'] != digest(body)[:32]
                or saved['gate'] != proof or saved['pack_run_id'] != self.key
                or [s['run_id'] for s in saved['sources']] != self.ids or self.index.current('develop')):
            self.fail('Missing evidence or implicit dispatch')
        self.check_no_dispatch(saved, receipt)
        final = self.close_pack(read)
        if not final['accepted'] or set(self.read_run()['task_states'].values()) != {'S'}:
            self.fail(final)
        self.port.dispatch.assert_called_once()
        self.check_reservation(saved, receipt)

    def check_reservation(self, saved, receipt):
        card = self.root / 'task' / 'train-pack-handoff.yaml'
        original = card.read_bytes()
        card.write_bytes(original.replace(b'title: ', b'title: changed-'))
        try:
            self.check_no_dispatch(saved, receipt)
        finally:
            card.write_bytes(original)
        op = saved['operation_id']
        if self.fetch('assembly/' + op)['dispatch_receipt'] is not None:
            self.fail('Pack Checkout fabricated a dispatch')
        request = dict(pack_id=receipt['pack_id'], revision=saved['queue_revision'])
        result = self.post(request, 'dispatch')
        retry = self.cli('dispatch', receipt['pack_id'], '--revision', str(saved['queue_revision']))
        if result['run_ids'] != self.ids or result != retry:
            self.fail('CLI readback disagrees with HTTP')
        committed = result['dispatch_receipt']
        if (not committed or committed['status'] != 'reserved' or committed['promotion_run_id'] is not None
                or committed['reason'] != 'awaiting_promotion_binding' or committed['operation_id'] != op
                or committed['source_run_ids'] != self.ids or committed['manifest_digest'] != saved['manifest_digest']
                or self.fetch('assembly')['dispatch_slot']['dispatch_receipt'] != committed
                or self.cli('assembly', 'selection', op)['dispatch_receipt'] != committed):
            self.fail('Missing committed receipt')
        reserved = self.index.current('develop') or {}
        again = dispatch.reserve_dispatch(self.root, self.fleet, saved['queue_revision'], receipt['pack_id'])
        if (reserved != again or self.index.current('develop') != reserved or reserved.get('promotion_run_id')
                or reserved['phase'] != 'pending_promotion' or reserved['manifest_digest'] != receipt['manifest_digest']
                or reserved['pack_checkout']['run_id'] != self.key or self.index.pack(receipt['pack_id']) != saved):
            self.fail('Explicit reservation must be persistent, idempotent and unbound')
        try:
            dispatch.verify_reservation(self.root, self.index, dict(reserved, tree_sha='0' * 40))
        except dispatch.LandingBlocked:
            if self.index.current('develop') != reserved:
                self.fail('A bad readback modified the reservation')
        else:
            self.fail('A changed tree was credited as the original reservation')
        self.index.release_unbound('develop', receipt['pack_id'], saved['queue_revision'])
        released = self.fetch('assembly/' + op)['dispatch_receipt']
        if released['status'] != 'released' or released['merge_sha'] is not None:
            self.fail('Released reservation incorrectly credited as landing')
        if self.index.current('develop') or self.index.pack(receipt['pack_id']) != saved:
            self.fail('Release must retain the original immutable manifest')

    def check_no_dispatch(self, saved, receipt):
        try:
            dispatch.reserve_dispatch(self.root, self.fleet, saved['queue_revision'], receipt['pack_id'])
        except dispatch.LandingBlocked as exc:
            if str(exc) != 'native_pack_required' or self.index.current('develop'):
                raise
        else:
            self.fail('Local manifest bypassed the promotion gate')

    def green_handoff(self):
        self.arm()
        self.host.sweep()
        self.consume()
        reply = self.gate()
        if not self.finish(reply):
            self.fail(reply)
        self.open_handoff(self.diagnose(reply, green=True))

    def test_new_preview_after_live_verification_stops_reservation(self):
        self.green_handoff()
        write = self.local(handoff.WRITE)
        if not self.close_pack(self.local(handoff.READ))['accepted']:
            self.fail(write)
        key = write['handoff']['pack_id']
        revision = self.fleet.read().revision
        original = dispatch.check_dispatch_live

        def change(*args):
            original(*args)
            later = self.preview()
            if later['queue_revision'] != revision or later['operation_id'] == self.request['operation_id']:
                self.fail('Expected board-only revision drift')

        with patch.object(dispatch, 'check_dispatch_live', change):
            try:
                dispatch.reserve_dispatch(self.root, self.fleet, revision, key)
            except dispatch.QueueChanged as exc:
                if str(exc) != 'native_pack_superseded' or self.index.current('develop'):
                    raise
            else:
                self.fail('Stale preview reserved despite a changed board')

    def test_lost_handoff_reply_reopens_without_authorizing_stale_checkout(self):
        self.green_handoff()
        storage = type(self.fleet.storage)
        original = storage.handoff

        def interrupted(db, *args):
            original(db, *args)
            raise OSError('reply lost after commit')

        with patch.object(storage, 'handoff', interrupted):
            if 'error' not in self.local(handoff.WRITE):
                self.fail('Expected interruption')
        read = self.local(handoff.READ)
        if not read.get('ready'):
            self.fail(read)
        key = read['handoff']['pack_id']
        before = self.index.pack(key)
        self.fleet.set_pause(self.fleet.read().revision, paused=True, reason='stale')
        if (self.close_pack(read)['accepted'] or 'error' not in self.local(handoff.READ)
                or self.index.pack(key) != before or self.index.current('develop')):
            self.fail('Stale handoff authorized or destroyed')

    def test_queue_changed_after_verification_does_not_publish(self):
        self.green_handoff()
        storage = type(self.fleet.storage)
        original = storage.handoff
        attempted = []

        def race(db, selection, assembly, manifest, authorize):
            attempted.append(manifest['pack_id'])
            self.fleet.set_pause(self.fleet.read().revision, paused=True, reason='changed during write')
            original(db, selection, assembly, manifest, authorize)

        with patch.object(storage, 'handoff', race):
            result = self.local(handoff.WRITE)
        if (result.get('error') != 'unverified_handoff' or len(attempted) != 1 or self.index.pack(attempted[0])
                or self.fleet.storage.read(identity='train-handoff:' + self.key) or self.index.current('develop')):
            self.fail(result)

    def check_tamper(self, proof):
        snapshot = self.read_run()
        finish = next(d for d in snapshot['decisions'] if d['kind'] == 'external_operation_finished')
        finish['delivery_id'] = '0' * 32
        try:
            gate.verify(self.root, snapshot, proof)
        except fixture.WorkspaceError as exc:
            if str(exc) != 'stale_pack_await':
                raise
        else:
            self.fail('Changed delivery identity accepted')

    def diagnose(self, reply, *, green):
        if not self.checkout.submit(self.caller, gate.TRIAGE, 'claim')['accepted']:
            self.fail('Triage did not unlock')
        args = {'gate_call_id': reply['call_id']}
        for extra in ({'eject': True}, {'gate_call_id': self.assembly['call_id']}):
            denied = dispatch_task_tool(self.service, self.caller, gate.TRIAGE, gate.DIAGNOSE, {**args, **extra})
            if 'error' not in denied:
                self.fail(denied)
        result = dispatch_task_tool(self.service, self.caller, gate.TRIAGE, gate.DIAGNOSE, args)
        report = result['diagnosis']
        if (report['ejection_authorized'] or report['dispatchable'] or result['ready'] != green
                or bool(report['comparisons']) == green or report['base_sha'] != self.original['base_sha']):
            self.fail(result)
        for pair in report['comparisons']:
            if set(pair['candidate']) & set(pair['remainder']) or not pair['remainder']:
                self.fail('Invalid comparison split')
        accepted = self.checkout.submit(self.caller, gate.TRIAGE, 'success', {'call_id': result['call_id']})
        if accepted['accepted'] != green:
            self.fail(accepted)
        if not green:
            self.check_blocked()
        return result

    def check_blocked(self):
        try:
            self.checkout.submit(self.caller, handoff.TASK, 'claim')
        except ControlDenied:
            if self.read_run()['task_states'][gate.TRIAGE] != 'R':
                self.fail('Red triage left the active claim')
        else:
            self.fail('Red triage unlocked handoff')

    def github(self, argv, label, cwd, *, data):
        if argv[:5] != ['gh', 'api', '--hostname', 'github.com', '--method'] or cwd != self.repo or not label:
            self.fail(argv)
        method, path = argv[5:7]
        base = f"repos/{self.original['repository']}/"
        if method == 'POST' and argv[7:] == ['--input', '-']:
            return self.send(self.original, path, json.loads(data), lambda: None)
        if method != 'GET' or data is not None or not path.startswith(base):
            self.fail(argv)
        key = path.removeprefix(base)
        if key == 'actions/workflows/pack.yml':
            return dict(id=78, path='.github/workflows/pack.yml', state='active')
        if key == 'actions/workflows/78/runs?per_page=1':
            return dict(total_count=1, workflow_runs=[dict(id=804)])
        return self.read_path(key)

    def test_github_transport_checks_grant_and_pins_response(self):
        grant = Mock(return_value=False)
        self.host.pack_dispatch = pack_dispatch(self.repo, grant, self.port.lookup)
        with patch('evolis.connectors.github.github_delivery._cli', side_effect=self.github) as api:
            if self.start_pack().get('error') != 'pack_dispatch_not_authorized':
                self.fail('Unauthorized transport')
            api.assert_not_called()
            grant.return_value = True
            reply = self.start_pack()
            if reply.get('task_state') != 'Q' or reply['pin']['actions_run_id'] != self.response['workflow_run_id']:
                self.fail(reply)
            self.now += 61  # A late first sweep still probes the pinned attempt before the deadline.
            self.host.sweep()
            self.consume()
            posts = [call for call in api.call_args_list if call.args[0][5] == 'POST']
        if len(posts) != 1 or self.gate()['gate']['status'] != 'passed':
            self.fail('Expected one dispatch and exact late readback')

    def test_deadline_before_first_sweep_does_not_retry_or_report_red(self):
        self.arm()
        self.now += self.original['timeout_seconds']
        self.host.sweep()
        self.consume()
        self.reader.assert_not_called()
        self.port.dispatch.assert_called_once()
        if self.gate().get('error') != 'pack_await_blocked:timeout':
            self.fail('Expired Pack must time out without a verdict')

    def test_timeout_after_running_is_not_red(self):
        self.run_data.update(status='in_progress', conclusion=None)
        self.arm()
        self.host.sweep()
        self.now += self.original['timeout_seconds']
        self.host.sweep()
        self.consume()
        if self.gate().get('error') != 'pack_await_blocked:timeout':
            self.fail('Timeout is not red')

    def test_incomplete_jobs_do_not_authorize_checkout(self):
        self.arm()
        self.rows['total_count'] = 2
        for delta in (0, 1, 2, 4):
            self.now += delta
            self.host.sweep()
        self.consume()
        if self.gate().get('error') != 'pack_await_blocked:incomplete_jobs':
            self.fail('Incomplete jobs credited')

    def test_cancellation_in_q_never_delivers(self):
        self.arm()
        if not cancellation.cancel_run(self.root, self.key)['changed']:
            self.fail('Fixture did not cancel')
        self.host.sweep()
        self.reader.assert_not_called()
        self.deliver.assert_not_called()
        self.port.dispatch.assert_called_once()

    def test_red_is_comparison_only(self):
        self.run_data['conclusion'] = self.job['conclusion'] = 'failure'
        self.arm()
        self.host.sweep()
        self.consume()
        reply = self.gate()
        proof = reply['gate']
        if (proof['status'] != 'red_for_triage' or proof['failed_jobs'] != ['integration']
                or proof['triage'] != 'comparison_required' or proof['ejection_authorized'] or proof['dispatchable']):
            self.fail(proof)
        if not self.finish(reply) or self.diagnose(reply, green=False)['diagnosis'][
                'comparison_plan']['scope']['original_trigger_id'] != self.trigger:
            self.fail('Exact red should enter triage with the original trigger')

    def test_unauthorized_injection_and_lost_response(self):
        self.host.pack_dispatch = None
        if self.start_pack().get('error') != 'pack_dispatch_not_authorized' or 'error' not in self.start_pack(pin={}):
            self.fail('Host-only authority accepted from caller')
        self.host.pack_dispatch = self.port
        self.port.dispatch.side_effect = TimeoutError
        if 'error' not in self.start_pack() or 'error' not in self.start_pack():
            self.fail('Unknown dispatch was treated as sent')
        self.port.lookup.return_value = self.response
        original = self.now
        self.now += 20
        if self.arm()['started_at'] != original:
            self.fail('Recovery must not renew the trigger deadline')
        self.host.sweep()
        self.consume()
        if 'error' not in self.start_pack() or not self.gate().get('ready'):
            self.fail('A duplicate start replaced the terminal receipt')
        self.port.dispatch.assert_called_once()

    def test_protection_removed_after_dispatch_cannot_pass(self):
        self.arm()
        self.protected = False
        self.host.sweep()
        self.consume()
        if self.gate().get('error') != 'pack_await_blocked:stale_target':
            self.fail('Unprotected branch credited')

    def test_rerun_is_not_red(self):
        self.arm()
        self.run_data['run_attempt'] = 2
        self.host.sweep()
        self.consume()
        if self.gate().get('error') != 'pack_await_blocked:stale_target':
            self.fail('Rerun credited')

    def test_network_breaker_is_not_red(self):
        self.arm()
        self.reader.side_effect = GitHubReadError('timeout')
        for delta in (0, 1, 2, 4):
            self.now += delta
            self.host.sweep()
        self.consume()
        if self.gate().get('error') != 'pack_await_blocked:network_unavailable':
            self.fail('Degraded network classified as CI failure')
