"""Production AST ratchets discovered by the full Release CI unittest suite."""
import ast
import unittest
from types import SimpleNamespace

from scripts.reachability_guard import ownership_violations, reachable, scan, unreachable


PORT_DEBT = {
    'CostCatalog: evolis.core.cost.catalog.PackagedCostCatalog',
    'HostAdapter: evolis.adapters.claude_code.adapter.ClaudeCodeAdapter',
    'TrajectoryStore: evolis.core.trajectory.v1_store.SQLiteTrajectoryStore',
    'WorkflowProvider: no registered implementation',
}
WRITE_DEBT = {
    'snapshot: evolis.core.run_events:_publish',
    'snapshot: evolis.storage.legacy:save_run',
    'snapshot: evolis.workflows.merge_train.journal:save_run',
}


def node(source, package='evolis'):
    return SimpleNamespace(tree=ast.parse(source), package=package)


class ProductionReachabilityTests(unittest.TestCase):
    def test_production_ratchets(self):
        ports, writes = scan()
        self.assertLessEqual(ports, PORT_DEBT)
        self.assertLessEqual(writes, WRITE_DEBT)
        self.assertEqual(ports, PORT_DEBT, 'Prune resolved port debt from the baseline')
        self.assertEqual(writes, WRITE_DEBT, 'Prune resolved ownership debt from the baseline')

    def test_orphan_surface_does_not_make_an_adapter_reachable(self):
        root = 'evolis.surfaces.cli.cli'
        provider = 'evolis.adapters.demo'
        modules = {
            root: node('pass'),
            'evolis.surfaces.unused': node('from evolis.adapters import demo'),
            provider: node('from evolis.ports.host import HostAdapter as Host\nclass Demo(Host): pass'),
        }
        roots = frozenset({root})
        self.assertNotIn(provider, reachable(modules, roots))
        self.assertIn(f'HostAdapter: {provider}.Demo', unreachable(modules, roots))
        modules[root] = node('from evolis.surfaces import unused')
        self.assertIn(provider, reachable(modules, roots))
        self.assertNotIn(f'HostAdapter: {provider}.Demo', unreachable(modules, roots))

    def test_aliased_low_level_calls_outside_owners_are_rejected(self):
        source = ('from evolis.storage.state import save_run as persist\n'
                  'from evolis.adapters.hermes.external_wake_cli import resume_local_session as submit\n'
                  'persist(db, run)\nsubmit(profile, session, message)')
        self.assertEqual(ownership_violations({'evolis.surfaces.demo': node(source)}), {
            'snapshot: evolis.surfaces.demo:save_run', 'wake: evolis.surfaces.demo:resume_local_session',
        })
