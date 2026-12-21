"""Red triage proposes bounded, ordered checks. No provider or ejection authority."""

from unittest import TestCase

from evolis.connectors.git.workspace import WorkspaceError
from evolis.train import comparison
from evolis.train.graph import digest

__all__: list[str] = []


def proposal(ids, *, call='gate', claim='triage', **changes):
    proof = {'triggered': True, 'status': 'red_for_triage', 'base_sha': 'a' * 40, 'trigger_id': 'b' * 64,
             'failed_jobs': ['integration'], **changes}
    report = dict(gate_digest=digest(proof), gate_call_id=call, triage_claim_id=claim)
    return comparison.plan(report, proof, ids)


def matching(plan, outcome):
    probes = {p['probe_id']: p['ordered_source_run_ids'] for p in plan['probes']}
    return [path['candidate'] for path in plan['paths']
            if all(outcome(probes[s['probe_id']]) == s['required'] for s in path['steps'])]


class ComparisonTests(TestCase):
    def test_each_single_fault_requires_a_green_base_and_ordered_remainder(self):
        for count in range(2, 9):
            ids = [f'{n:032x}' for n in reversed(range(count))]
            plan = proposal(ids)
            probes = {p['probe_id']: p['ordered_source_run_ids'] for p in plan['probes']}
            if (plan != proposal(ids) or len(probes) != len(plan['probes'])
                    or [p['candidate'] for p in plan['paths']] != ids):
                self.fail('Unstable or incomplete plan')
            for path in plan['paths']:
                suspect = path['candidate']
                steps = path['steps']
                expected = {tuple(probes[s['probe_id']]): s['required'] for s in steps}
                if (len(steps) != len(expected) or len(steps) > plan['limit'] or probes[steps[0]['probe_id']]
                        or expected[()] != 'passed' or expected[suspect,] != 'failed'
                        or expected[tuple(i for i in ids if i != suspect)] != 'passed'):
                    self.fail(path)
                hits = matching(plan, lambda group, bad=suspect: 'failed' if bad in group else 'passed')
                if hits != [suspect]:
                    self.fail(hits)

    def test_no_match_on_interaction_only_multiple_faults_bad_base_or_unknown(self):
        plan = proposal(['a', 'b', 'c'])
        for result in (lambda group: 'failed' if len(group) > 1 else 'passed',
                       lambda group: 'failed' if set(group) & {'a', 'c'} else 'passed',
                       lambda group: 'failed' if not group or 'b' in group else 'passed',
                       lambda group: 'timeout' if 'b' in group else 'passed'):
            if matching(plan, result):
                self.fail('Insufficient evidence matched a path')

    def test_only_the_next_probe_is_consumable_and_terminal_paths_close(self):
        for ids in (['a', 'b'], ['a', 'b', 'c']):
            checks = proposal(ids)
            for path in checks['paths']:
                observed = []
                for step in path['steps']:
                    cursor = comparison.advance(checks, observed)
                    if cursor['candidate'] or cursor['next_probe']['probe_id'] != step['probe_id']:
                        self.fail(cursor)
                    observed.append((step['probe_id'], step['required']))
                final = comparison.advance(checks, observed)
                if final != dict(candidate=path['candidate'], next_probe=None, blocked_by=None):
                    self.fail(final)
                self.reject(checks, observed + observed[:1])
                self.reject(checks, observed[1:])
                self.reject(checks, observed[:1] * 2)
                self.reject(checks, [(observed[0][0], 'timeout')])
                self.reject(proposal(ids, claim='other'), observed)

    def reject(self, checks, observed):
        try:
            comparison.advance(checks, observed)
        except WorkspaceError:
            return
        self.fail('Unexpected comparison accepted')

    def test_no_attribution_after_ambiguous_terminal_sequence(self):
        checks = proposal(['a', 'b'])
        for outcomes in (['failed'], ['passed', 'failed', 'failed'], ['passed', 'passed', 'passed']):
            observed = []
            for verdict in outcomes:
                probe = comparison.advance(checks, observed)['next_probe']
                observed.append((probe['probe_id'], verdict))
            cursor = comparison.advance(checks, observed)
            if cursor != dict(blocked_by='inconclusive', candidate=None, next_probe=None):
                self.fail(cursor)
            self.reject(checks, observed + observed[:1])

    def test_stale_or_reordered_probes_are_distinct(self):
        ids = ['a', 'b', 'c']
        pinned = {p['probe_id'] for p in proposal(ids)['probes']}
        for changed in (proposal(ids[::-1]), proposal(ids, claim='new'), proposal(ids, call='new'),
                        proposal(ids, trigger_id='d' * 64), proposal(ids, base_sha='e' * 40)):
            if not pinned.isdisjoint(p['probe_id'] for p in changed['probes']):
                self.fail('Reused an obsolete comparison')

    def test_invalid_or_over_budget_never_yields_a_partial_path(self):
        for invalid in (lambda: proposal([]), lambda: proposal(['a']), lambda: proposal(['a', 'a']),
                        lambda: proposal(['a', 'b'], status='passed'), lambda: proposal(['a', 'b'], triggered=False),
                        lambda: proposal(['a', 'b'], failed_jobs=[])):
            try:
                invalid()
            except WorkspaceError:
                continue
            self.fail('Invalid input accepted')
        large = proposal([str(i) for i in range(16)])
        if large['blocked_by'] != 'comparison_budget' or large['probes'] or large['paths']:
            self.fail('Partial budget accepted')
