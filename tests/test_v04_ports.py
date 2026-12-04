"""Freeze the v0.4 adapter-facing Python API without loading adapters."""

from dataclasses import FrozenInstanceError
from decimal import Decimal
from inspect import Parameter, getmembers, isfunction, signature
from itertools import combinations
from typing import get_args, get_type_hints
import unittest

from evolis.ports import (
    PRIMARY_REPO_KEY, BranchRef, CostCatalog, DelegationPort, DelegationTarget,
    HostAdapter, HostCapability, HostTier, MulticaTarget, NodeExecutor, NodeKind,
    ProjectRepository, PullRequestRef, Tier2HostAdapter, Tier3HostAdapter, TokenRates,
    TrackerPort, VcsPort, WorkflowProvider, WorkItem, host_tier, validate_repo_key,
)


class PythonPortsTests(unittest.TestCase):
    def test_host_tiers_require_every_lower_tier_capability(self):
        capabilities = get_args(HostCapability)
        self.assertCountEqual(capabilities, ('mcp', 'hooks', 'resume', 'native_prompt', 'approval_events'))
        mcp = {'mcp'}
        tier2 = mcp | {'hooks', 'resume'}
        tier3 = tier2 | {'native_prompt', 'approval_events'}
        for count in range(len(capabilities) + 1):
            for offered in combinations(capabilities, count):
                with self.subTest(offered=offered):
                    expected = next((level for required, level in (
                        (tier3, HostTier.NATIVE_PROMPT_AND_APPROVAL),
                        (tier2, HostTier.HOOKS_AND_RESUME),
                        (mcp, HostTier.MCP),
                    ) if required.issubset(offered)), None)
                    self.assertIs(host_tier(iter(offered)), expected)
        self.assertIn(Tier2HostAdapter, Tier3HostAdapter.__bases__)
        self.assertIn(HostAdapter, Tier2HostAdapter.__bases__)

    def test_tracker_preserves_multiple_repositories_and_relationships(self):
        repos = (ProjectRepository('org/app'), ProjectRepository('org/docs'))
        branches = (BranchRef('org/app', 'fix'), BranchRef('org/docs', 'fix'))
        prs = (PullRequestRef('org/app', '17'), PullRequestRef('org/docs', '17'))
        item = WorkItem('100', 'Fix the app and docs', 'open', labels=('fix',),
                        project_id='p', project_repos=repos, branches=branches, prs=prs,
                        parent='99', depends_on=('101', '102'))
        self.assertEqual(item.project_repos, repos)
        self.assertEqual(item.branches, branches)
        self.assertEqual(item.prs, prs)
        self.assertEqual(item.parent, '99')
        self.assertEqual(item.depends_on, ('101', '102'))
        self.assertEqual(get_type_hints(TrackerPort.list_project_repositories)['return'],
                         tuple[ProjectRepository, ...])
        with self.assertRaises(FrozenInstanceError):
            setattr(item, 'parent', 'other')

    def test_each_vcs_operation_requires_an_explicit_repository_key(self):
        operations = {name: method for name, method in getmembers(VcsPort, isfunction)
                      if not name.startswith('_')}
        self.assertTrue(operations)
        for name, method in operations.items():
            with self.subTest(operation=name):
                parameters = signature(method).parameters
                key = parameters['repo_key']
                self.assertIs(key.kind, Parameter.KEYWORD_ONLY)
                self.assertIs(key.default, Parameter.empty)
                self.assertIs(key.annotation, str)

    def test_execution_repo_policy_defaults_to_primary_and_fails_closed(self):
        self.assertEqual(PRIMARY_REPO_KEY, 'primary')
        self.assertEqual(validate_repo_key(), 'primary')
        self.assertEqual(validate_repo_key('primary'), 'primary')
        for key in ('docs', '', 'PRIMARY', 'primary ', None, 1):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'primary'):
                validate_repo_key(key)

    def test_workflow_executor_kinds_and_delegation_target_signatures(self):
        self.assertCountEqual(get_args(NodeKind), ('agent', 'deterministic', 'gate', 'external_await'))
        self.assertIs(get_type_hints(vars(NodeExecutor)['kind'].fget)['return'], NodeKind)
        self.assertEqual(tuple(signature(WorkflowProvider.get_workflow).parameters), ('self', 'workflow_id'))
        self.assertEqual(tuple(signature(DelegationPort.delegate).parameters),
                         ('self', 'operation_id', 'target', 'goal'))
        self.assertEqual(tuple(signature(DelegationPort.await_operation).parameters), ('self', 'operation_id'))
        self.assertEqual(get_type_hints(DelegationPort.delegate)['target'], DelegationTarget)
        self.assertCountEqual(get_args(get_type_hints(MulticaTarget)['kind']), ('multica:agent', 'multica:squad'))
        self.assertNotEqual(MulticaTarget('multica:agent', 'id'), MulticaTarget('multica:squad', 'id'))

    def test_cost_lookup_distinguishes_unknown_from_zero_rates(self):
        self.assertEqual(get_type_hints(CostCatalog.get_rates)['return'], TokenRates | None)
        self.assertEqual(tuple(signature(CostCatalog.get_rates).parameters), ('self', 'provider', 'model'))
        free = TokenRates(Decimal(0), Decimal(0), Decimal(0), Decimal(0))
        self.assertIsNotNone(free)
        with self.assertRaises(FrozenInstanceError):
            setattr(free, 'output_tokens', Decimal('1.5'))


if __name__ == '__main__':
    unittest.main()
