from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch

from evolis.checkout import BUILTIN_ACCEPTANCE, Checkout
from evolis.run_store import RunStore
from evolis.session_binding import Caller, ControlDenied, SessionBinding
from evolis.workflow import CapabilityRegistry, WorkflowLoadError


class CheckoutTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for directory in ('workflow', 'task'):
            (self.root / directory).mkdir()
        (self.root / 'workflow' / 'example.yaml').write_text('''\
schema: evolis.workflow/v1
id: example
tasks:
  - {id: A, uses: first, rely: []}
  - {id: B, uses: second, rely: [A]}
''', encoding='utf-8')
        self.first = self.root / 'task' / 'first.yaml'
        self.first.write_text('''\
title: First
guide: A guide
tools: []
acceptance: []
checkout:
  success:
    metadata: {count: integer}
    evidence: {report: file, link: url}
  fail:
    evidence: {failure_report: file}
    methods: [{method: evolis.nonzero_exit}]
''', encoding='utf-8')
        (self.root / 'task' / 'second.yaml').write_text('''\
title: Second
guide: B guide
tools: []
acceptance: []
''', encoding='utf-8')
        self.registry = CapabilityRegistry({}, BUILTIN_ACCEPTANCE)
        self.binding = SessionBinding(self.root)
        self.checkout = Checkout(self.binding, BUILTIN_ACCEPTANCE)
        self.caller = Caller('parent', 'route')
        self.run_id = self.binding.run(self.caller, {'workflow_name': 'example'}, self.registry)['run_id']
        self.files = self.root / 'evolis' / 'evidence' / self.run_id
        self.files.mkdir(parents=True)

    def submit(self, action, metadata=None, evidence=None, **call):
        return self.checkout.submit(self.caller, 'A', action, metadata, evidence, **call)

    def read(self):
        return RunStore(self.root).read(self.run_id)

    def test_concurrent_claim_only_one_publication(self):
        both = Barrier(2, timeout=5)
        read = self.binding.bound_run

        def same_revision(caller):
            snapshot = read(caller)
            both.wait()
            return snapshot

        with patch.object(self.binding, 'bound_run', side_effect=same_revision):
            with ThreadPoolExecutor(max_workers=2) as pool:
                outcomes = list(pool.map(lambda _: self.submit('claim'), range(2)))
        self.assertEqual(sum(item.get('accepted', False) for item in outcomes), 1)
        self.assertEqual(self.read()['revision'], 1)
        self.assertEqual(self.read()['task_states'], {'A': 'R', 'B': 'C'})
        with self.assertRaises(ControlDenied):
            self.submit('claim')

    def test_authority_and_stale_claim_not_mutated(self):
        with self.assertRaises(ControlDenied):
            self.checkout.submit(Caller('child', 'route'), 'A', 'claim')
        with self.assertRaises(ControlDenied):
            self.checkout.submit(self.caller, 'B', 'claim')
        with self.assertRaises(ControlDenied):
            self.submit('success')
        self.assertEqual(self.read()['revision'], 0)
        self.submit('claim')
        snapshot = self.read()
        control = snapshot['control']
        control['binding']['binding_id'] = 'replacement'
        self.binding.store.commit(self.run_id, expected_revision=1, task_states={},
                                  decision={'kind': 'fixture'}, control=control)
        with self.assertRaises(ControlDenied):
            self.submit('attempt')
        control['execution_allowed'] = False
        committed = self.binding.store.commit(self.run_id, expected_revision=2, task_states={},
                                              decision={'kind': 'fixture'}, control=control)
        with self.assertRaises(ControlDenied):
            self.submit('attempt')
        self.assertEqual(self.read(), committed)

    def test_frozen_rules_and_single_commit_for_success_unlock(self):
        self.submit('claim')
        self.first.unlink()
        result = self.submit('success', {'count': True}, {
            'report': {'kind': 'file', 'ref': 'missing.txt'},
            'link': {'kind': 'url', 'ref': 'https://user:secret@example.test/'},
        })
        self.assertFalse(result['accepted'])
        self.assertEqual(result['receipt']['to'], 'R')
        self.assertEqual([item.split(':')[0] for item in result['receipt']['missing']],
                         ['metadata.count', 'evidence.report', 'evidence.link'])
        self.assertEqual(self.read()['task_states'], {'A': 'R', 'B': 'C'})
        self.assertEqual(self.read()['decisions'][-1]['evidence'], {})
        (self.files / 'report.txt').write_text('count=3', encoding='utf-8')
        before = self.read()
        evidence = {'report': {'kind': 'file', 'ref': 'report.txt'},
                    'link': {'kind': 'url', 'ref': 'https://example.invalid/report'}}
        result = self.submit('success', {'count': 3}, evidence)
        after = self.read()
        self.assertEqual(after['revision'], before['revision'] + 1)
        self.assertEqual(after['task_states'], {'A': 'S', 'B': 'P'})
        self.assertEqual(after['decisions'][-1]['task_states'], after['task_states'])
        self.assertEqual(after['decisions'][-1]['evidence'], evidence)
        self.assertEqual(after['control']['claims'], {})
        self.assertTrue(result['accepted'])
        self.assertEqual((result['current']['task_name'], result['current']['next'], result['current']['guide']),
                         ('B', 'claim', 'B guide'))
        with self.assertRaises(ControlDenied):
            self.submit('attempt')
        self.checkout.submit(self.caller, 'B', 'claim')
        done = self.checkout.submit(self.caller, 'B', 'success')
        self.assertEqual((done['current']['state'], done['current']['next']), ('S', 'logout'))

    def test_record_evidence_attributes_turn_and_claim_without_advancing(self):
        self.submit('claim')
        before = self.read()
        (self.files / 'report.txt').write_text('count=3', encoding='utf-8')
        result = self.checkout.record_evidence(self.caller, 'A', {'count': 3}, {
            'report': {'kind': 'file', 'ref': 'report.txt'},
            'link': {'kind': 'url', 'ref': 'https://example.invalid/report'},
        }, turn_id='evidence-turn')
        self.assertTrue(result['recorded'])
        after = self.read()
        self.assertEqual(after['task_states'], before['task_states'])
        decision = after['decisions'][-1]
        self.assertEqual(decision['kind'], 'checkout_evidence')
        self.assertEqual(decision['turn_id'], 'evidence-turn')
        self.assertEqual(decision['binding_id'], before['control']['binding']['binding_id'])
        self.assertEqual(decision['claim_id'], before['control']['claims']['A']['claim_id'])

    def test_malformed_url_escape_cannot_unlock_successor(self):
        self.submit('claim')
        (self.files / 'report.txt').write_text('count=3', encoding='utf-8')
        report = {'kind': 'file', 'ref': 'report.txt'}
        for ref in ('https://%ZZ/report', 'https://example.invalid/report%',
                    'https://example.invalid/report?value=%A', 'https://example.invalid/report#%GG'):
            with self.subTest(ref=ref):
                result = self.submit('success', {'count': 3}, {
                    'report': report, 'link': {'kind': 'url', 'ref': ref},
                })
                self.assertFalse(result['accepted'])
                self.assertEqual(result['receipt']['to'], 'R')
                self.assertEqual([item.split(':')[0] for item in result['receipt']['missing']],
                                 ['evidence.link'])
                committed = self.read()
                self.assertEqual(committed['task_states'], {'A': 'R', 'B': 'C'})
                self.assertEqual(committed['decisions'][-1]['evidence'], {'report': report})

        link = {'kind': 'url', 'ref': 'https://example.invalid/a%20b?value=%2f#%25'}
        result = self.submit('success', {'count': 3}, {'report': report, 'link': link})
        self.assertTrue(result['accepted'])
        committed = self.read()
        self.assertEqual(committed['task_states'], {'A': 'S', 'B': 'P'})
        self.assertEqual(committed['decisions'][-1]['evidence']['link'], link)

    def test_commit_receipt_lost_after_successful_r_to_r_attempt(self):
        self.submit('claim')
        commit = self.binding.store.commit

        def lost(*args, **kwargs):
            commit(*args, **kwargs)
            raise TimeoutError('receipt lost')

        with patch.object(self.binding.store, 'commit', side_effect=lost) as writer:
            result = self.submit('attempt', {'observed': 'original'}, call_id='call-2', turn_id='turn-1')
            self.assertEqual(writer.call_count, 1)
        self.assertIn('not confirmed', result['error'])
        fresh = Checkout(SessionBinding(self.root), BUILTIN_ACCEPTANCE)
        found = fresh.receipt(self.caller, 'A', 'call-2')['receipts'][0]
        self.assertEqual((found['from'], found['to'], found['revision']), ('R', 'R', 2))
        self.assertEqual(found['metadata'], {'observed': 'original'})
        self.assertEqual(fresh.receipt(self.caller, 'A', 'not-committed')['receipts'], [])
        self.assertEqual(self.read()['revision'], 2)
        same_call = self.submit('attempt', call_id='call-2', turn_id='turn-1')
        self.assertEqual(same_call['receipt'], found)
        self.assertEqual(self.read()['revision'], 2)
        self.submit('attempt', call_id='call-2', turn_id='turn-2')
        self.assertEqual(len(fresh.receipt(self.caller, 'A', 'call-2')['receipts']), 2)
        with self.assertRaises(ControlDenied):
            fresh.receipt(Caller('child', 'route'), 'A', 'call-2')

    def test_wait_requires_a_concrete_question_and_records_it(self):
        self.submit('claim')
        self.assertEqual(self.submit('attempt', {'external_question': ' '})['receipt']['to'], 'R')
        result = self.submit('attempt', {'external_question': 'Which build should be checked?'})
        self.assertTrue(result['accepted'])
        self.assertEqual(self.read()['task_states'], {'A': 'B', 'B': 'C'})
        self.assertEqual(self.read()['decisions'][-1]['external_question'], 'Which build should be checked?')
        with self.assertRaises(ControlDenied):
            self.submit('success')

    def test_failure_requires_task_verifier_to_confirm(self):
        self.submit('claim')
        self.assertEqual(self.submit('fail', {'status': 'F'})['receipt']['to'], 'R')
        report = self.files / 'failure.json'
        evidence = {'failure_report': {'kind': 'file', 'ref': 'failure.json'}}
        for unproven in ('{}', '{"exit_code": 0}', '{"exit_code": -9}', '{"exit_code": true}'):
            report.write_text(unproven, encoding='utf-8')
            self.assertFalse(self.submit('fail', evidence=evidence)['accepted'])
        report.write_text('{"exit_code": 1}', encoding='utf-8')
        result = self.submit('fail', evidence=evidence)
        self.assertEqual(self.read()['task_states'], {'A': 'F', 'B': 'C'})
        self.assertEqual(result['current']['state'], 'F')
        self.assertTrue(result['accepted'])

    def test_runtime_verifier_error_is_not_failure_or_success(self):
        self.submit('claim')
        (self.files / 'failure.json').write_text('{"exit_code": 1}', encoding='utf-8')
        self.checkout = Checkout(self.binding, {})  # Frozen verifier is unavailable.
        result = self.submit('fail', evidence={'failure_report': {'kind': 'file', 'ref': 'failure.json'}})
        self.assertFalse(result['accepted'])
        self.assertIn('could not run', result['receipt']['error'])
        self.assertEqual(self.read()['task_states'], {'A': 'E', 'B': 'C'})

    def test_prepublication_failure_keeps_the_entire_snapshot(self):
        self.submit('claim')
        (self.files / 'report.txt').write_text('count=3', encoding='utf-8')
        old = self.read()
        with patch('evolis.run_store._replace', side_effect=OSError('disk full')) as replace:
            result = self.submit('success', {'count': 3}, {'report': {'kind': 'file', 'ref': 'report.txt'},
                                 'link': {'kind': 'url', 'ref': 'https://example.invalid/report'}})
            self.assertEqual(replace.call_count, 1)
        self.assertIn('not confirmed', result['error'])
        self.assertEqual(self.read(), old)

    def test_does_not_read_outside_evidence_directory(self):
        self.submit('claim')
        (self.files / 'dir').mkdir()
        for ref in ('../secret', 'dir', 'C:/secret', 'CON.txt', '//server/secret', 'dir\\secret'):
            with self.subTest(ref=ref):
                result = self.submit('attempt', evidence={'result': {'kind': 'file', 'ref': ref}})
                self.assertFalse(result['accepted'])
                self.assertEqual(result['receipt']['evidence'], {})

    def test_task_checkout_schema_reports_field(self):
        self.first.write_text(self.first.read_text(encoding='utf-8').replace('count: integer', 'count: any'),
                              encoding='utf-8')
        with self.assertRaisesRegex(WorkflowLoadError, r'checkout\.success\.metadata\.count'):
            RunStore(self.root).create('example', self.registry)
