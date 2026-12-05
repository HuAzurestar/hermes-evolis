from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from evolis import checkout as legacy_checkout
from evolis.core import checkout as core_checkout
from evolis.core.checkout import Checkout
from evolis.core.session_binding import Caller, SessionBinding
from evolis.core.workflow_registry import ContextVerifier, WorkflowHooks, WorkflowRegistry


def example_tool():
    return {'handled': True}


class WorkflowRegistryTests(unittest.TestCase):
    def test_workflow_policies_do_not_leak_to_other_workflows(self):
        registry = WorkflowRegistry()
        registry.register('test-workflow', WorkflowHooks(entry_binding=example_tool),
                          tools={'test_tool': example_tool})
        self.assertIs(registry.hooks('test-workflow').entry_binding, example_tool)
        self.assertIsNone(registry.hooks('other-workflow').entry_binding)
        self.assertEqual(registry.tools()['test_tool'](), {'handled': True})
        registry.tools().clear()
        self.assertIn('test_tool', registry.tools())

    def test_duplicate_verifier_leaves_registration_unchanged(self):
        registry = WorkflowRegistry()
        registry.register('test-workflow', WorkflowHooks(), verifiers={'test.verify': example_tool})
        with self.assertRaisesRegex(ValueError, 'duplicate capability'):
            registry.register('other-workflow', WorkflowHooks(entry_binding=example_tool),
                              tools={'other_tool': example_tool}, verifiers={'test.verify': example_tool})
        self.assertIsNone(registry.hooks('other-workflow').entry_binding)
        self.assertNotIn('other_tool', registry.tools())
        self.assertEqual(registry.verifiers(), {'test.verify': example_tool})

    def test_legacy_checkout_is_the_same_module(self):
        self.assertIs(legacy_checkout, core_checkout)
        self.assertIs(legacy_checkout.Checkout, Checkout)
        self.assertIn('evolis.verification_passed', legacy_checkout.BUILTIN_ACCEPTANCE)

    def test_registered_workflow_runs_with_a_custom_checkout_verifier(self):
        calls = []

        def verify(metadata, _files):
            return [] if metadata.get('marker') == 'ok' else ['missing marker']

        def verify_context(snapshot, task, claim, _metadata, _files):
            calls.append((snapshot['definition']['id'], task, claim))
            return []

        registry = WorkflowRegistry()
        registry.register('local-extension', WorkflowHooks(), verifiers={
            'extension.marker': verify, 'extension.claim': ContextVerifier(verify_context),
        })
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'workflow').mkdir()
            (root / 'task').mkdir()
            (root / 'workflow' / 'local-extension.yaml').write_text(
                'schema: evolis.workflow/v1\nid: local-extension\ntasks:\n'
                '  - {id: gate, uses: gate, rely: []}\n', encoding='utf-8',
            )
            (root / 'task' / 'gate.yaml').write_text(
                'title: Gate\nguide: Verify marker\ntools: []\n'
                'acceptance: [{method: extension.marker}, {method: extension.claim}]\n', encoding='utf-8',
            )
            binding = SessionBinding(root)
            caller = Caller('custom-session', 'custom-route')
            view = binding.run(caller, {'workflow_name': 'local-extension'}, registry.capabilities())
            self.assertEqual(view['task_name'], 'gate')
            checkout = Checkout(binding, registry.verifiers(), registry=registry)
            claim = checkout.submit(caller, 'gate', 'claim')['receipt']['claim_id']
            self.assertFalse(checkout.submit(caller, 'gate', 'success')['accepted'])
            self.assertTrue(checkout.submit(caller, 'gate', 'success', {'marker': 'ok'})['accepted'])
            self.assertEqual(binding.bound_run(caller)['task_states'], {'gate': 'S'})
            self.assertEqual(calls, [('local-extension', 'gate', claim)] * 2)

    def test_builtin_report_verifier_uses_injected_self_test_hook(self):
        method = 'evolis.verification_passed'
        verifiers = {method: core_checkout.BUILTIN_ACCEPTANCE[method]}

        def self_test(snapshot, report):
            self.assertEqual(snapshot['definition']['id'], 'custom')
            return [] if report.get('custom_ok') else ['custom self-test rejected report']

        registry = WorkflowRegistry()
        registry.register('custom', WorkflowHooks(self_test=self_test), verifiers=verifiers)
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'workflow').mkdir()
            (root / 'task').mkdir()
            (root / 'workflow' / 'custom.yaml').write_text(
                'schema: evolis.workflow/v1\nid: custom\ntasks:\n'
                '  - {id: gate, uses: gate, rely: []}\n', encoding='utf-8',
            )
            (root / 'task' / 'gate.yaml').write_text(
                f'title: Gate\nguide: Verify report\ntools: []\nacceptance: [{{method: {method}}}]\n'
                'checkout:\n  success:\n    evidence: {verification_report: file}\n', encoding='utf-8',
            )
            binding = SessionBinding(root)
            caller = Caller('custom-session', 'custom-route')
            view = binding.run(caller, {'workflow_name': 'custom'}, registry.capabilities())
            evidence = {'verification_report': {'kind': 'file', 'ref': 'report.json'}}
            report = root / 'evolis' / 'evidence' / view['run_id'] / 'report.json'
            report.parent.mkdir(parents=True, exist_ok=True)
            checkout = Checkout(binding, verifiers, registry=registry)
            checkout.submit(caller, 'gate', 'claim')
            report.write_text('{"command": "check", "exit_code": 0}', encoding='utf-8')
            result = checkout.submit(caller, 'gate', 'success', evidence=evidence)
            self.assertIn(f'{method}: custom self-test rejected report', result['receipt']['missing'])
            report.write_text('{"command": "check", "exit_code": 0, "custom_ok": true}', encoding='utf-8')
            self.assertTrue(checkout.submit(caller, 'gate', 'success', evidence=evidence)['accepted'])
