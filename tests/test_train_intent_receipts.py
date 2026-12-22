"""Native intent correlation across formal CI, baseline and subset in one disposable Profile."""

from unittest import TestCase

import test_train_actions_await as fixture
from train_intent_host import Sender

from evolis.core.await_engine import AwaitStore
from evolis.core.continuation import Continuation
from evolis.core.task_tools import dispatch_task_tool
from evolis.train import assembly, subset, trigger
from evolis.train.graph import digest

__all__: list[str] = []


class IntentReceiptTests(TestCase):
    def setUp(self):
        self.case = fixture.PackAwaitTests('test_red_is_comparison_only')
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.case.host.pack_dispatch = None
        self.receipts: list[dict] = []
        self.call = ''

    def diagnostic(self, tool, **extra):
        case = self.case
        return dispatch_task_tool(case.service, case.caller, trigger.TRIAGE, tool,
                                  dict(gate_call_id=self.call, **extra), external=case.host, turn_id='diagnostic')

    def start(self, sender):
        if sender.tool == trigger.START:
            return self.case.start_pack()
        if sender.tool == trigger.BASE_START:
            return self.diagnostic(sender.tool)
        return self.diagnostic(sender.tool, probe_id=sender.plan['probe_id'])

    def refused(self, sender, *, reserved):
        reply = self.start(sender)
        code = 'pack_dispatch_reconcile_required' if reserved else 'pack_dispatch_not_authorized'
        run = self.case.read_run()
        if (reply.get('error') != code or run['task_states'][sender.plan['task_name']] != 'R'
                or run['control'].get('await') or len(sender.intents()) != int(reserved) or sender.posts):
            self.fail((code, reply))

    def test_revocation_between_reservation_and_send_leaves_read_only_uncertainty(self):
        sender = Sender(self.case, self.case.original, 805)
        sender.install()
        sender.revoke_after_intent = True
        self.refused(sender, reserved=True)
        scope = sender.unique()
        if not sender.auth.grant['revoked'] or scope['grant_digest'] == digest(sender.auth.grant):
            self.fail('Expected a grant revoked after the intent was committed')
        reader = sender.reconnect()
        self.refused(reader, reserved=True)
        reader.auth.receipts.assert_called_once_with(sender.trigger)
        if reader.file.exists() or reader.unique() != scope:
            self.fail('Recovery invented a response or changed the original intent')

    def lose_response(self, sender):
        self.refused(sender, reserved=False)
        sender.install()
        grant = sender.auth.grant
        if self.receipts:
            sender.auth.grants.return_value = [dict(grant, owner_digest=self.previous_owner)]
            self.refused(sender, reserved=False)
            sender.auth.grants.return_value = [grant]
        grant['revoked'] = True
        self.refused(sender, reserved=False)
        grant['revoked'] = False
        result = self.start(sender)
        if (result.get('error') != 'pack_dispatch_reconcile_required' or not sender.file.exists()
                or sender.posts != ['actions/workflows/78/dispatches'] or self.case.read_run()['control'].get('await')):
            self.fail(result)
        scope = sender.unique()
        if scope['grant_digest'] != digest(grant) or grant['approval_id'] in str(scope):
            self.fail('Incorrect or overexposed grant')
        self.previous_owner = grant['owner_digest']
        return scope

    def reject_mismatches(self, reader, scope):
        real, = reader.lookup(reader.trigger)
        if real['intent_digest'] != digest(scope):
            self.fail('Receipt does not bind the full committed intent')
        changed = dict(scope, started_at=scope['started_at'] + 1)
        wrong_clock = dict(real, intent_digest=digest(changed))
        reader.auth.receipts.side_effect = None
        for records in ([], [wrong_clock], [real, real], *[[row] for row in self.receipts]):
            reader.auth.receipts.return_value = records
            self.refused(reader, reserved=True)
        reader.auth.receipts.side_effect = reader.lookup
        reader.actor += 1
        self.refused(reader, reserved=True)
        reader.actor -= 1
        self.receipts.append(real)

    def recover(self, sender):
        scope = self.lose_response(sender)
        reader = sender.reconnect()
        self.reject_mismatches(reader, scope)
        reply = self.start(reader)
        pin = dict(scope, actions_run_id=sender.number, actions_attempt=1)
        case = self.case
        if reply.get('task_state') != 'Q' or reply['pin'] != pin or reader.posts or reader.unique() != scope:
            self.fail(reply)
        reader.auth.grants.assert_not_called()
        reader.auth.principal.assert_not_called()
        receipt, op = case.read_run()['decisions'][-2:]
        _, provider, tool = trigger.ROUTES[sender.tool]
        if (receipt['call_id'] != reply['call_id'] or op['provider'] != provider
                or op['operation_id'] != reply['operation_id'] or op['target']['source_id'] != sender.trigger
                or op['started_at'] != scope['started_at'] or case.now < sender.auth.grant['expires_at']):
            self.fail('Recovery changed clock or provider identity')
        self.consume(reader, op, tool)
        if tool == trigger.TOOL:
            result, field = case.gate(), 'gate'
        elif tool == trigger.BASE_READ:
            result, field = self.diagnostic(tool), 'baseline'
        else:
            result, field = self.diagnostic(tool, probe_id=sender.plan['probe_id']), 'subset'
        proof = result[field]
        if (proof['pin'] != pin or proof['await_id'] != op['operation_id'] or proof['trigger_id'] != sender.trigger
                or proof['dispatchable'] or proof['ejection_authorized'] or reader.posts or len(sender.posts) != 1):
            self.fail('Mismatched readback or duplicate send')
        return result

    def consume(self, reader, op, tool):
        case = self.case
        # A second restart, now in Q: observation cannot depend on any sender port.
        case.host.close()
        case.host = case.new_host()
        case.host.sweep()
        case.deliver.assert_called_once()
        state = AwaitStore.for_profile(case.root).read(op['operation_id'])
        token = case.deliver.call_args.args[0]
        wake = Continuation(case.service, case.deliver).consume(case.caller, f'read-{reader.number}', token)
        if not wake or tool not in wake['context'] or state.started_at != op['started_at'] or not state.readback:
            self.fail('Missing original result after restart')
        case.host.sweep()
        case.deliver.assert_called_once()
        case.deliver.reset_mock()

    def test_three_independent_grants_recover_only_their_own_durable_response(self):
        case = self.case
        red = self.recover(Sender(case, case.original, 805))
        if red['gate']['status'] != 'red_for_triage' or not case.finish(red):
            self.fail(red)
        case.diagnose(red, green=False)
        self.call = red['call_id']
        base = assembly.baseline(case.root, case.read_run(), self.call)
        if not self.recover(Sender(case, base, 806))['baseline_passed']:
            self.fail('Baseline did not pass')
        plan = self.diagnostic(subset.PREPARE)['plan']
        sub = self.recover(Sender(case, plan, 807))
        if sub['subset']['status'] != 'passed' or sub['ready'] or sub['ejection_authorized']:
            self.fail(sub)
        decisions = case.read_run()['decisions']
        intents = [d for d in decisions if d['kind'] == 'delivery_write_intent']
        phases = [case.original, base, plan]
        if ([d['write_key'] for d in intents] != ['pack:' + phase['trigger_id'] for phase in phases]
                or len({d['pack_scope']['grant_digest'] for d in intents}) != len(phases)
                or len({d['delivery_id'] for d in decisions if d['kind'] == 'external_operation_finished'})
                != len(phases)):
            self.fail('A phase inherited another grant, write or wake')
