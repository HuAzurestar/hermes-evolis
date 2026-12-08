"""Roll up classified trajectory observations without involving the HTTP layer."""
from collections import Counter, defaultdict
from typing import get_args

from evolis.contracts.dashboard import ErrorClassCount, FrictionCount, FrictionHotspot, HealthMetrics, RunRevisionRef
from evolis.ports.trajectory import ErrorClass, FrictionCode

from .read_trajectory import task_label

__all__ = ['health_metrics', 'diagnostics', 'signal']

_ERRORS = frozenset(get_args(ErrorClass))
_FRICTION = frozenset(get_args(FrictionCode))
_LEGACY_CLASSES = {'guide_mismatch': 'state_desync', 'control_denied': 'permission_policy',
                   'timeout_or_hang': 'timeout'}
_SUBTYPES = frozenset(('host_approval_timeout', 'ci_not_triggered', 'heat_approval_not_requested',
                      'idle_spin', 'guide_mismatch', 'review_rejected', 'patch_conflict', 'control_denied')) | _ERRORS


def signal(event):
    """Classifications stay independent; never infer a code from an error."""
    error = event['error_class'] or _LEGACY_CLASSES.get(event['error_kind'])
    code, kind = event['friction_code'], event['kind']
    if kind == 'run.stalled_alert':
        code, error = 'F7', error or 'idle_spin'
    elif kind != 'friction_detected':
        code = None
    return (error if error in _ERRORS else None, code if code in _FRICTION else None)


def health_metrics(runs, events, *, ended_before):
    completed = {run_id for run_id, run in runs.items() if run['control_state'] == 'completed'
                 and (ended_before is None or (run['updated_at'] is not None and run['updated_at'] < ended_before))}
    friction, revised, silent = set(), set(), set()
    detections = waste = opportunities = 0
    for event in events:
        run_id = event['run_id']
        count = event['occurrences']
        _, code = signal(event)
        if code:
            detections += count
            friction.add(run_id)
        if code == 'F7':
            silent.add(run_id)
        revision = event['checkout_action'] == 'revise'
        if revision:
            revised.add(run_id)
        if (event['track'], event['kind']) in {('agent', 'llm.usage'), ('agent', 'llm.error'),
                                              ('evolis', 'task.checkout')}:
            opportunities += count
            if revision or event['outcome'] in ('error', 'interrupted', 'denied'):
                waste += count
    seen = len(runs)
    return HealthMetrics(runs_observed=seen, completion_rate=len(completed) / seen if seen else None,
                         friction_free_first_pass_rate=len(completed - friction - revised) / seen if seen else None,
                         friction_density=detections / seen if seen else None,
                         waste_rate=waste / opportunities if opportunities else None,
                         silent_false_run_count=len(silent))


def diagnostics(runs, events):
    errors, codes, hits = Counter(), Counter(), Counter()
    refs = defaultdict(set)
    for event in events:
        error, code = signal(event)
        count = event['occurrences']
        if error:
            errors[error] += count
        if not code:
            continue
        codes[code] += count
        run_id = event['run_id']
        run = runs[run_id]
        task = task_label(event['diagnostic_task'], run['task_states'])
        subtype = next((label for label in (event['subtype'], event['error_kind'], error) if label in _SUBTYPES), code)
        key = run['repository'], run['workflow_id'], task, subtype
        hits[key] += count
        # Only link exact snapshots available to the detail endpoint. Never
        # silently replace a recorded historical revision with the latest.
        if event['diagnostic_revision'] == run['revision']:
            refs[key].add((run_id, run['revision']))
    hotspots = [FrictionHotspot(repository=key[0], workflow=key[1], task=key[2], subtype=key[3], count=hits[key],
                                drilldown=[RunRevisionRef(run_id=run_id, revision=revision)
                                           for run_id, revision in sorted(refs[key])])
                for key in sorted(hits, key=lambda key: (-hits[key], key[0], key[1], key[2] or '', key[3]))]
    return dict(error_classes=[ErrorClassCount.model_validate({'error_class': key, 'count': n})
                               for key, n in sorted(errors.items())],
                friction_codes=[FrictionCount.model_validate({'friction_code': key, 'count': n})
                                for key, n in sorted(codes.items())], hotspots=hotspots)
