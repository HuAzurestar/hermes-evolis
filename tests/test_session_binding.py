from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from evolis.session_binding import Caller, ControlDenied, SessionBinding, require_execution
from evolis.run_store import RunConflictError
from evolis.workflow import CapabilityRegistry


class BindingTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        workflow = self.root / 'workflow'
        workflow.mkdir()
        (self.root / 'task').mkdir()
        (workflow / 'example.yaml').write_text(
            'schema: evolis.workflow/v1\nid: example\ntasks:\n'
            '  - {id: a, uses: a, rely: []}\n', encoding='utf-8')
        (self.root / 'task' / 'a.yaml').write_text(
            'title: First\nguide: A guide\ntools: []\nacceptance: []\n', encoding='utf-8')
        self.service = SessionBinding(self.root)
        self.registry = CapabilityRegistry({}, {})
        self.main = Caller('main', 'route')
        self.other = Caller('other', 'route')  # Deliberately the same route.

    def create(self):
        return self.service.run(self.main, {'workflow_name': 'example'}, self.registry)

    def test_lifecycle_and_route_are_independent(self):
        self.assertEqual(self.service.list(self.main, 'workflow'), {'workflows': ['example']})
        created = self.create()
        self.assertEqual((created['state'], created['guide'], created['next']), ('P', 'A guide', 'claim'))
        run_id = created['run_id']
        reloaded = SessionBinding(self.root)
        old = reloaded.store.read(run_id)
        self.assertEqual(old['control']['binding']['session_key'], 'route')
        self.assertEqual(reloaded.list(self.main, 'workflow_run'), {'runs': [created]})
        self.assertEqual(reloaded.list(self.other, 'workflow_run'), {'runs': []})
        with self.assertRaises(ControlDenied):
            self.create()
        with self.assertRaises(ControlDenied):
            reloaded.run(self.other, {'run_id': run_id}, self.registry)
        with self.assertRaises(ControlDenied):
            reloaded.logout(self.other)
        self.assertEqual(reloaded.store.read(run_id), old)
        self.assertEqual(reloaded.run(Caller('main', 'new-route'), {'run_id': run_id}, self.registry), created)
        self.assertEqual(reloaded.store.read(run_id)['control']['binding']['session_key'], 'new-route')
        self.assertEqual(reloaded.logout(self.main), {'run_id': run_id, 'unbound': True})
        committed = reloaded.store.read(run_id)
        self.assertEqual(committed['task_states'], old['task_states'])
        self.assertEqual(committed['control'], {'binding': None, 'execution_allowed': False, 'claims': {}})
        with self.assertRaises(ControlDenied):
            require_execution(committed, self.main, task_id='a')
        with self.assertRaises(ControlDenied):
            reloaded.run(self.main, {'run_id': run_id}, self.registry)
        self.assertNotEqual(self.create()['run_id'], run_id)

    def test_claim_generation_permission_and_logout_handoff(self):
        run_id = self.create()['run_id']
        store = self.service.store
        snapshot = store.read(run_id)
        require_execution(snapshot, self.main, task_id='a')
        with self.assertRaises(ControlDenied):
            require_execution(snapshot, self.other, task_id='a')
        with self.assertRaises(ControlDenied):
            require_execution(snapshot, self.main, task_id='a', claim_id='claim')
        control = snapshot['control']
        control['claims']['a'] = {'claim_id': 'claim', 'binding_id': control['binding']['binding_id']}
        current = store.commit(run_id, expected_revision=0, task_states={'a': 'R'},
                               decision={'kind': 'claim'}, control=control)
        require_execution(current, self.main, task_id='a', claim_id='claim')
        with self.assertRaises(ControlDenied):
            self.service.logout(self.main)
        self.assertEqual(store.read(run_id), current)
        for field, value in [('execution_allowed', False), ('binding_generation', 'stale')]:
            candidate = store.read(run_id)
            if field == 'execution_allowed':
                candidate['control'][field] = value
            else:
                candidate['control']['binding']['binding_id'] = value
            with self.assertRaises(ControlDenied):
                require_execution(candidate, self.main, task_id='a', claim_id='claim')
        with self.assertRaises(RunConflictError):
            store.commit(run_id, expected_revision=0, task_states={}, decision={'kind': 'stale'})

    def test_creation_requires_route_and_logout_failure_does_not_revoke(self):
        with self.assertRaises(ControlDenied):
            self.service.run(Caller('main', ''), {'workflow_name': 'example'}, self.registry)
        self.assertEqual(list(self.service.store.list_runs()), [])
        run_id = self.create()['run_id']
        with patch('evolis.run_store._replace', side_effect=OSError('publication failed')):
            with self.assertRaises(OSError):
                self.service.logout(self.main)
        require_execution(self.service.store.read(run_id), self.main, task_id='a')

    def test_concurrent_creation_has_one_winner(self):
        def try_create(_):
            try:
                return self.create()['run_id']
            except ControlDenied:
                return None
        with ThreadPoolExecutor(max_workers=4) as pool:
            winners = [value for value in pool.map(try_create, range(8)) if value]
        self.assertEqual(len(winners), 1)
        self.assertEqual([run['run_id'] for run in self.service.store.list_runs()], winners)
