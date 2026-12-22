"""Disposable three-source Pack; no live approvals, network dispatches or production queue."""

import subprocess
import sys
from copy import deepcopy
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import test_train_subset as fixture

from evolis.connectors.git.workspace import WorkspaceError
from evolis.core.interaction import StaleInteraction, begin_interaction, resolve_interaction
from evolis.storage.train_queue import QueueStorage
from evolis.train import disposition, isolation, subset, trigger
from evolis.train.graph import digest

__all__: list[str] = []


class ThreeSourceTests(TestCase):
    def test_cold_subset_import_before_gate(self):
        root = Path(subset.__file__).resolve().parents[2]
        script = ("import sys; sys.path.insert(0, sys.argv[1]); from evolis.train import disposition, subset, gate; "
                  "assert disposition.READ in subset.TOOLS and disposition.READ in gate.TRIAGE_TOOLS")
        subprocess.run([sys.executable, '-IB', '-c', script, str(root)], check=True)  # noqa: S603 - fixed Python probe

    def test_middle_fault_ordered_complement_and_native_decision(self):
        fx = fixture.SubsetTests()
        self.addCleanup(fx.doCleanups)
        fx.source_numbers = (1, 2, 3)
        fx.setUp()
        case = fx.case
        left, bad, right = case.ids
        steps = [([left], 'success'), ([left, bad], 'failure'), ([bad], 'failure'), ([left, right], 'success')]
        results = [fx.run_probe(members, status) for members, status in steps]
        if (any('disposition_offer' in r for r in results[:-1]) or len(set(fx.sent)) != len(steps)
                or len(fx.sent) != len(steps)):
            self.fail('Premature offer or repeated dispatch')
        last = results[-1]
        offer = last['disposition_offer']
        scope = offer['failure_comparison']
        if (scope['suspect']['source_run_id'] != bad or scope['singleton'] != results[-2]['subset']
                or scope['remainder'] != last['subset'] or scope['baseline']['status'] != 'passed'
                or [m['source_run_id'] for m in scope['remaining_cars']] != [left, right]
                or scope['remainder_digest'] != digest([scope['remaining_cars'], last['subset']])):
            self.fail('Wrong evidence or reordered remainder')
        self.check_answer(fx, last, scope)
        case.check_blocked()

    def check_answer(self, fx, last, scope):
        case = fx.case
        key = last['probe_id']
        if 'error' not in fx.invoke(disposition.READ, probe_id=key, interaction_id='unconfirmed'):
            self.fail('Accepted missing confirmation')
        store = case.service.store
        claim = scope['claim_id']
        args = last['disposition_offer']['evolis_ask']
        blocked = begin_interaction(store, case.key, expected_revision=case.read_run()['revision'], claim_id=claim,
                                    turn_id='triage-form', call_id='fixture-question', **args)
        iid = blocked['decisions'][-1]['interaction_id']
        if blocked['task_states'][trigger.TRIAGE] != 'B':
            self.fail('No native wait')
        fields = dict(expected_revision=blocked['revision'], claim_id=claim, interaction_id=iid)
        resolved = resolve_interaction(store, case.key, source='evolis_dashboard', answers=['确认隔离并重排'], **fields)
        try:
            resolve_interaction(store, case.key, source='hermes', answers=['退回源修复'], **fields)
        except StaleInteraction:
            pass
        else:
            self.fail('Second decision accepted')
        report = fx.invoke(disposition.READ, probe_id=key, interaction_id=iid)
        if (not report.get('disposition') or report['ready'] or report['dispatchable'] or report['ejection_authorized']
                or report['disposition'] != dict(decision='isolate', interaction_id=iid, applied=False,
                                                 interaction_call_id='fixture-question', offer_call_id=last['call_id'],
                                                 scope_digest=digest(scope))):
            self.fail(report)
        self.check_scope(resolved, last['call_id'], iid)
        args = dict(probe_id=key, interaction_id=iid, read_call_id=report['call_id'])
        self.check_refusals(case, dict(args, gate_call_id=last['gate_call_id']))
        self.check_recovery(fx, args, scope)

    def check_refusals(self, case, args):
        for choice, decision in [('保留并暂停', 'hold'), ('退回源修复', 'repair')]:
            run = case.read_run()
            rows = run['decisions']
            reply = next(d for d in rows if d['kind'] == 'interaction_result')
            reply['interaction_result']['responses'][0]['user_response'] = choice
            read = next(d for d in rows if d['kind'] == 'task_tool_finished' and d['call_id'] == args['read_call_id'])
            read['result']['disposition']['decision'] = decision
            try:
                isolation.apply(case.root, run, args, lambda: None, lambda: self.fail('Unexpected replay'))
            except WorkspaceError as exc:
                if str(exc) != 'isolation_not_confirmed':
                    self.fail(str(exc))
            else:
                self.fail('Non-isolation decision accepted')

    def check_recovery(self, fx, args, scope):
        case = fx.case
        before = case.fleet.read()
        for field in args:
            if 'error' not in fx.invoke(isolation.APPLY, **{**args, field: 'foreign'}):
                self.fail('Unrelated disposition applied')
        if before != case.fleet.read():
            self.fail('Rejected requests changed the queue')
        commit = QueueStorage.isolate

        def lost(storage, *params):
            commit(storage, *params)
            raise OSError('lost response after SQLite commit')

        with patch.object(QueueStorage, 'isolate', lost):
            missed = fx.invoke(isolation.APPLY, **args)
        if 'error' not in missed or case.fleet.read().revision != before.revision + 1:
            self.fail(missed)
        with patch.object(QueueStorage, 'isolate') as writer:
            report = fx.invoke(isolation.APPLY, **args)
            again = fx.invoke(isolation.APPLY, **args)
            writer.assert_not_called()
        receipt = report.get('disposition', {})
        after = case.fleet.read()
        remaining = [c['source_run_id'] for c in scope['remaining_cars']]
        if (not receipt.get('applied') or receipt != again.get('disposition') or report['ready']
                or receipt['attempt_status'] != 'superseded' or receipt['next_route'] != 'new_pack_run'
                or receipt['remaining_source_run_ids'] != remaining or after.plan.ready != tuple(remaining)
                or receipt['committed_queue_revision'] != after.revision or after.revision != before.revision + 1
                or after.state.nodes[1].status != 'ejected' or report['dispatchable'] or report['ejection_authorized']):
            self.fail(report)
        if 'error' not in fx.invoke(disposition.READ, probe_id=args['probe_id'], interaction_id=args['interaction_id']):
            self.fail('Superseded Pack was reusable')

    def check_scope(self, run, call, iid):
        rows = run['decisions']
        result = next(d['result'] for d in rows if d.get('call_id') == call and d['kind'] == 'task_tool_finished')
        for field in ('binding_id', 'claim_id', 'stop_revision', 'call_id', 'turn_id', 'source', 'interaction_id'):
            changed = deepcopy(run)
            reply = next(d for d in changed['decisions'] if d['kind'] == 'interaction_result')
            reply[field] = 'foreign'
            self.reject(changed, result, iid)
        self.reject(run, result, 'foreign')
        tampered = deepcopy(run)
        wait = next(d for d in tampered['decisions'] if d['kind'] == 'interaction_wait')
        wait['interaction_spec']['questions'][0]['allow_other'] = True
        self.reject(tampered, result, iid)
        for choice, expected in [('保留并暂停', 'hold'), ('退回源修复', 'repair')]:
            alternate = deepcopy(run)
            reply = next(d for d in alternate['decisions'] if d['kind'] == 'interaction_result')
            reply['interaction_result']['responses'][0]['user_response'] = choice
            decision = disposition.readback(alternate, result, iid)
            if decision['decision'] != expected or decision['applied']:
                self.fail(decision)

    def reject(self, snapshot, result, iid):
        try:
            disposition.readback(snapshot, result, iid)
        except WorkspaceError:
            return
        self.fail('Unrelated response accepted')
