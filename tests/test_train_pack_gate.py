"""Only an accepted local conflict can bypass an Actions trigger, never the CI verdict."""

from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import test_train_pack_assembly as fixture

from evolis.core.task_tools import dispatch_task_tool, preflight_task_tool
from evolis.train import assembly, cancellation, gate, intake
from evolis.train.graph import digest

__all__: list[str] = []

_TASK = 'pack-gate'
_READ = 'train_pack_gate_read'


class GateTests(fixture.base.PackFixture):
    key: str
    path: Path
    call: str
    seed = fixture.AssemblyTests.seed
    begin_pack = fixture.AssemblyTests.begin_pack
    invoke = fixture.AssemblyTests.invoke
    accept = fixture.AssemblyTests.accept

    def setUp(self):
        super().setUp()
        tags = patch('evolis.connectors.github.merge_train.GitHubTrainVcs.fixed_tags', return_value=frozenset())
        tags.start()
        self.addCleanup(tags.stop)
        self.caller = fixture.Caller(uuid4().hex, uuid4().hex)
        self.service = fixture.SessionBinding(self.root)
        self.checkout = fixture.Checkout(self.service, fixture.BUILTIN_ACCEPTANCE)

    def prepare(self, *, conflict=True):
        if conflict:
            (self.repo / 'change-2').mkdir()
            fixture.base.flow.TrainScenario.commit_file(self.repo, 'change-2/other', 'upstream')
        self.begin_pack(gate=True)
        old = self.invoke()
        self.assembly = self.invoke()
        if old['assembly'] != self.assembly['assembly']:
            self.fail('Assembly retry replaced the checkpoint')
        if not self.accept(self.assembly['call_id']):
            self.fail('Native assembly was not accepted')
        if not self.checkout.submit(self.caller, _TASK, 'claim')['accepted']:
            self.fail('Gate did not unlock')
        return old['call_id']

    def gate(self, **extra):
        args = {'assembly_call_id': self.assembly['call_id'], **extra}
        return dispatch_task_tool(self.service, self.caller, _TASK, _READ, args)

    def finish(self, receipt):
        return self.checkout.submit(self.caller, _TASK, 'success', {'call_id': receipt['call_id']})['accepted']

    def test_scoped_readback_only(self):
        if preflight_task_tool(intake.WORKFLOW, _TASK, _READ, None) is not None:
            self.fail('Missing native gate route')
        for workflow, task in ((intake.WORKFLOW, 'pack-assemble'), (fixture.base.PROMOTE, _TASK)):
            if not preflight_task_tool(workflow, task, _READ, None):
                self.fail(f'Gate unexpectedly allowed on {workflow}/{task}')

    def test_only_accepted_conflict_no_actions_verdict(self):
        old = self.prepare()
        for args in ({'assembly_call_id': old}, {'assembly_call_id': self.call}, {'status': 'passed'},
                     {'head_sha': self.base}, {'trigger': True}):
            if 'error' not in self.gate(**args):
                self.fail(f'Unexpectedly admitted {args}')
        before = self.fleet.storage.snapshot()
        refs = fixture.base.flow.git(self.repo, 'show-ref')
        with patch('evolis.train.assembly.git.assemble') as merge:
            receipt = self.gate()
            proof = receipt['gate']
            if self.gate()['gate'] != proof:
                self.fail('Readback changed the gate proof')
            if (proof['status'] != 'not_triggered_conflict' or proof['triggered'] is not False
                    or proof['dispatchable'] is not False
                    or proof['assembly_digest'] != digest(self.assembly['assembly'])
                    or proof['assembly_call_id'] != self.assembly['call_id']):
                self.fail(proof)
            if {'head_sha', 'tree_sha', 'conclusion', 'passed', 'provider_run_id', 'pack_id'}.intersection(proof):
                self.fail('No CI verdict or candidate may be issued for a conflict')
            if self.finish(self.assembly) or not self.finish(receipt):
                self.fail('Only the gate receipt should be accepted')
            merge.assert_not_called()
        if self.fleet.storage.snapshot() != before or fixture.base.flow.git(self.repo, 'show-ref') != refs:
            self.fail('Gate mutated queue or refs')
        if any(r['kind'] in {'await_operation', 'delivery_write_intent', 'external_operation_started'}
               for r in self.service.store.read(self.key)['decisions']):
            self.fail('Conflict must not start external work')

    def test_external_history_and_forged_conclusion_block_checkout(self):
        self.prepare()
        receipt = self.gate()
        snapshot = self.service.store.read(self.key)
        claim = snapshot['control']['claims'][_TASK]['claim_id']
        metadata = {'call_id': receipt['call_id']}
        for row in ({'kind': 'task_tool_started', 'task_name': _TASK, 'tool_name': 'train_pack_gate_start'},
                    {'kind': 'await_operation'}, {'kind': 'external_operation_started'},
                    {'kind': 'external_operation_finished'}, {'kind': 'delivery_write_intent'}):
            altered = dict(snapshot, decisions=[*snapshot['decisions'], row])
            if not assembly.success_gate(self.root, altered, _TASK, claim, metadata):
                self.fail(f'Unsafe history accepted: {row}')
        if not gate.verify(self.root, snapshot, dict(receipt['gate'], conclusion='success')):
            self.fail('Untrusted CI conclusion accepted')
        if not self.finish(receipt):
            self.fail('Unmodified native receipt should still verify')

    def test_assembled_candidate_requires_real_actions(self):
        self.prepare(conflict=False)
        denied = self.gate()
        if self.assembly['assembly']['status'] != 'assembled' or denied.get('error') != 'actions_receipt_required':
            self.fail(denied)
        if self.finish(denied) or self.service.store.read(self.key)['task_states'][_TASK] != 'R':
            self.fail('Missing Actions receipt unlocked the gate')

    def test_dirty_conflict_fails_both_read_and_checkout(self):
        self.prepare()
        receipt = self.gate()
        if not receipt['ready']:
            self.fail(receipt)
        (self.path / 'foreign').write_text('preserve', encoding='utf-8')
        if 'error' not in self.gate() or self.finish(receipt):
            self.fail('Stale conflict passed readback or Checkout')

    def test_cancel_with_gate_read_keeps_front_and_frees_safe_tail(self):
        index, front, self.request = self.behind(deferred=True)
        self.prepare(conflict=False)
        if self.gate().get('error') != 'actions_receipt_required':
            self.fail('Unexpected gate outcome')
        if not cancellation.cancel_run(self.root, self.key)['changed']:
            self.fail('Cancellation did not commit')
        if self.fetch('assembly-tail')['reservation'] is not None:
            self.fail('A read-only gate must not strand a safe tail')
        if index.current('develop') != front or not self.path.is_dir():
            self.fail('Unexpected front or workspace change')
