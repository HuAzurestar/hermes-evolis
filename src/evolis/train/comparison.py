"""Conditional comparison paths for a verified red Pack. Never dispatch or assign blame."""

from ..connectors.git.workspace import WorkspaceError  # noqa: TID252 - relocatable Hermes payload
from .graph import digest

__all__ = ['plan']

_LIMIT = 6
_MIN_CARS = 2


def _path(ids, suspect):
    # A prefix can itself be the singleton or its ordered complement. Never request it twice.
    expected = {(): 'passed'}
    low, high = 0, len(ids)
    while high - low > 1:
        mid = (low + high) // 2
        if suspect < mid:
            high = mid
            expected[ids[:mid]] = 'failed'
        else:
            low = mid
            expected[ids[:mid]] = 'passed'
    expected[ids[suspect:suspect + 1]] = 'failed'
    expected[ids[:suspect] + ids[suspect + 1:]] = 'passed'
    return expected


def plan(report, proof, source_ids) -> dict:
    """List mutually exclusive branches, not a schedule. Unknown results match no path."""
    ids = tuple(source_ids)
    if (len(ids) < _MIN_CARS or len(set(ids)) != len(ids) or proof['status'] != 'red_for_triage'
            or not proof['failed_jobs'] or not proof['triggered'] or report['gate_digest'] != digest(proof)):
        raise WorkspaceError('invalid_comparison_scope')
    # The original trigger binds the policy, selection, assembly tree, claim and binding epoch.
    scope = dict(gate_digest=report['gate_digest'], gate_call_id=report['gate_call_id'],
                 triage_claim_id=report['triage_claim_id'], base_sha=proof['base_sha'],
                 original_trigger_id=proof['trigger_id'], ordered_source_run_ids=list(ids))
    probes = {}
    paths = []
    for index, source in enumerate(ids):
        path = _path(ids, index)
        if len(path) > _LIMIT:
            return dict(scope=scope, limit=_LIMIT, blocked_by='comparison_budget', probes=[], paths=[])
        steps = []
        for members, required in path.items():
            key = digest([scope, list(members)])
            probes[key] = dict(probe_id=key, ordered_source_run_ids=list(members))
            steps.append(dict(probe_id=key, required=required))
        paths.append(dict(candidate=source, steps=steps))
    return dict(scope=scope, limit=_LIMIT, blocked_by=None, probes=list(probes.values()), paths=paths)
