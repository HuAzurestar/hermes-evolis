"""Offline RSI feedback and shareable, structure-only benchmark artifacts."""

from collections import Counter, defaultdict
from decimal import Decimal
from hashlib import sha256
import json
import math
import re

from .trajectory import OUTCOMES, TOKEN_FIELDS
from .trajectory_stats import ANNOTATION, checkout_action, summarize

BENCHMARK = 'evolis.trajectory.benchmark/v1'
COMPARISON = 'evolis.trajectory.comparison/v1'
SELECTIONS = ('run', 'failed', 'rework')
COHORTS = ('workflow', 'task', 'prompt', 'skill', 'model')
TERMINALS = {
    'task.checkout': 'evolis', 'task_tool.finished': 'evolis',
    'turn.finished': 'agent', 'tool.finished': 'agent', 'session.finished': 'agent',
}
_EVENTS = frozenset((*TERMINALS, ANNOTATION, 'run.created', 'llm.usage', 'llm.error',
                    'turn.started', 'tool.started', 'task_tool.started'))
_OID = re.compile(r'(?:[a-f0-9]{40}|[a-f0-9]{64})')
_DIGEST = re.compile(r'[a-f0-9]{64}')
_CURRENCY = re.compile(r'[0-9]{1,256}(?:\.[0-9]{1,256})?')
_COVERAGE = ('checkout_events', 'known_checkout_actions', 'tool_finishes', 'known_tool_outcomes',
             'cache_usage_events', 'cache_input_tokens')
_FAILED = frozenset(('error', 'denied', 'interrupted'))


class AnnotationError(ValueError):
    """A validation error with a fixed, safe-to-display message."""


def annotate(store, *, run_id, outcome, task=None, label=None, note=None, author=None):
    """Record a manual label on an observed Run or unambiguous Task version."""
    labels = {'pass': 'ok', 'ui_quality': 'error', 'prompt_drift': 'error',
              'guide_mismatch': 'error', 'env_failure': 'error'}
    if label is not None and label not in labels:
        raise AnnotationError('unsupported outcome label')
    if outcome is None:
        outcome = labels.get(label)
    if not run_id.strip() or outcome not in OUTCOMES or (task is not None and not task.strip()):
        raise AnnotationError('a Run ID, supported outcome and optional nonempty Task are required')
    workflows = set()
    tasks = defaultdict(set)
    found = False
    for event in store.metadata_events(run_id=run_id, track='evolis'):
        if event['kind'] == ANNOTATION:
            continue
        found = True
        if event.get('workflow'):
            workflows.add(event['workflow'])
        if event.get('task'):
            tasks[event['task']].add(event.get('workflow'))
    if not found:
        raise AnnotationError('no Evolis observations for that Run')
    if task is not None:
        matches = [name for name in tasks if name == task or name.rpartition('@sha256:')[0] == task]
        if len(matches) != 1:
            raise AnnotationError('Task must match one observed version; use its full fingerprint if ambiguous')
        task = matches[0]
        workflows = tasks[task] - {None}
    return store.append(track='evolis', kind=ANNOTATION, trajectory_id=run_id, run_id=run_id,
                        workflow=next(iter(workflows)) if len(workflows) == 1 else None,
                        task=task, outcome=outcome,
                        payload={'outcome_label': label, 'note': note, 'author': author})


def annotations(store, *, run_id, task=None):
    """Return local annotation history without altering the Run."""
    rows = []
    for event in store.events(run_id=run_id, track='evolis', kind=ANNOTATION):
        name = event.get('task')
        if task and (name is None or task not in (name, name.rpartition('@sha256:')[0])):
            continue
        payload = store.resolve_payload(event) or {}
        rows.append({**{key: event.get(key) for key in ('event_id', 'task', 'outcome')},
                     **{key: payload.get(key) for key in ('outcome_label', 'note', 'author')}})
    return rows


def _digest(namespace, value):
    encoded = json.dumps([namespace, value], ensure_ascii=True, sort_keys=True, separators=(',', ':'))
    return sha256(encoded.encode('ascii')).hexdigest()


def _identities(event, dimension):
    fingerprints = event.get('fingerprints')
    version = fingerprints.get(dimension) if isinstance(fingerprints, dict) else None
    values = [version or event.get(dimension)]
    if dimension == 'skill' and isinstance(event.get('active_skills'), list):
        values.extend(event['active_skills'])
    return sorted({_digest(dimension, [event.get('provider'), value] if dimension == 'model' else value)
                   for value in values if isinstance(value, str) and value and '[REDACTED]' not in value})


def _observations(events, outcome_kind, pricing):
    # The query's flexible kind selector accepts arbitrary labels; the portable
    # artifact has a fixed list of terminal kinds and respects track boundaries.
    rows = (event for event in events if event['kind'] != outcome_kind or
            event['track'] == TERMINALS[outcome_kind])
    result = summarize(rows, outcome_kind=outcome_kind, pricing=pricing)
    return _metrics({
        'terminal_events': result['terminal_events'], 'outcomes': result['outcomes'],
        'success_rate': result['outcome_rates']['ok'], 'duration_ms': result['duration_ms'],
        'rework_count': result['rework_count'], 'wasted_tool_calls': result['wasted_tool_calls'],
        'cache_hit_rate': result['cache_hit_rate'], 'process_coverage': result['process_coverage'],
        'usage_events': result['usage_events'], 'tokens': result['tokens'],
        'token_reporting': result['token_reporting'], 'cost': result['cost'],
        'manual_outcomes': result['manual_outcomes'],
    })


def _project(event, resolve_payload):
    """Never retain prompt text, tool I/O, comments, raw IDs or raw payload refs."""
    kind = event['kind'] if event['kind'] in _EVENTS else 'other'
    action = checkout_action(event, resolve_payload)
    projected = {
        'kind': kind, 'track': event['track'], 'outcome': event.get('outcome'),
        'duration_ms': event.get('duration_ms'), 'usage': event.get('usage'),
        'payload': {'decision': {'action': action}} if action else None,
        # Pricing consumes the reported pair locally; neither label is exported.
        'provider': event.get('provider'), 'model': event.get('model'),
        'cohort_ids': {key: _identities(event, key) for key in COHORTS},
    }
    return projected, action


def export_benchmark(events, *, selection, outcome_kind, pricing=None, resolve_payload=None, base_sha=None):
    """Export whole observed Run slices selected by evidence in the queried window.

    base_sha, when provided, reads the immutable workspace baseline for each
    Run. It does not inspect the current checkout or infer missing context.
    """
    if selection not in SELECTIONS or outcome_kind not in TERMINALS:
        raise ValueError('unsupported benchmark selection or terminal kind')
    runs, failed, revised = defaultdict(list), set(), set()
    for event in events:
        run_id = event.get('run_id')
        if not run_id:
            continue
        safe, action = _project(event, resolve_payload)
        runs[run_id].append(safe)
        if (safe['track'] == 'evolis' and safe['kind'] in ('task.checkout', ANNOTATION)
                and safe['outcome'] in _FAILED):
            failed.add(run_id)
        if action == 'revise':
            revised.add(run_id)
    selected = runs.keys() if selection == 'run' else failed if selection == 'failed' else revised
    cases = []
    cohorts = {key: defaultdict(list) for key in COHORTS}
    all_rows = []
    for run_id in selected:
        rows = runs[run_id]
        all_rows.extend(rows)
        context: dict = {key: sorted({fp for row in rows for fp in row['cohort_ids'][key]}) for key in COHORTS}
        oid = base_sha(run_id) if base_sha is not None else None
        context['base_sha_fingerprint'] = _digest('git_base', oid) if isinstance(oid, str) and _OID.fullmatch(oid) else None
        for row in rows:
            for dimension in COHORTS:
                for fp in row['cohort_ids'][dimension]:
                    cohorts[dimension][fp].append(row)
        cases.append({
            'case_id': _digest('run', run_id),
            'input': {'event_kinds': dict(sorted(Counter(row['kind'] for row in rows).items()))},
            'context': context, 'context_sha256': _digest('context', context),
            'baseline': _observations(rows, outcome_kind, pricing),
            'assertions': {'expected_outcome': None, 'max_rework_count': None},
        })
    return {
        'schema': BENCHMARK, 'selection': selection, 'outcome_kind': outcome_kind,
        'pricing_fingerprint': None if pricing is None else _digest('pricing', {
            'rates': [[*pair, {key: str(value) for key, value in row.items()}]
                      for pair, row in sorted(pricing.rates.items())],
            'usd_to_cny': None if pricing.usd_to_cny is None else str(pricing.usd_to_cny),
        }),
        'cases': sorted(cases, key=lambda item: item['case_id']),
        'baseline': _observations(all_rows, outcome_kind, pricing),
        'cohorts': {key: {fp: _observations(rows, outcome_kind, pricing) for fp, rows in sorted(by_fp.items())}
                    for key, by_fp in cohorts.items()},
    }


def _object(value, keys=None):
    if not isinstance(value, dict) or (keys is not None and value.keys() != set(keys)):
        raise ValueError('invalid benchmark object')
    return value


def _count(value, nullable=False):
    if nullable and value is None:
        return None
    if type(value) is not int or value < 0:
        raise ValueError('invalid benchmark count')
    return value


def _rate(value):
    if value is not None and (type(value) not in (int, float) or not 0 <= value <= 1 or not math.isfinite(value)):
        raise ValueError('invalid benchmark rate')
    return value


def _fingerprint(value):
    if not isinstance(value, str) or not _DIGEST.fullmatch(value):
        raise ValueError('invalid benchmark fingerprint')
    return value


def _cost(value):
    if value is not None and (not isinstance(value, str) or not _CURRENCY.fullmatch(value)):
        raise ValueError('invalid benchmark cost')
    return value


def _metrics(row):
    row = _object(row, ('terminal_events', 'outcomes', 'success_rate', 'duration_ms', 'rework_count',
                        'wasted_tool_calls', 'cache_hit_rate', 'process_coverage', 'usage_events', 'tokens',
                        'token_reporting', 'cost', 'manual_outcomes'))
    duration = _object(row['duration_ms'], ('count', 'p50', 'p95'))
    cost = _object(row['cost'], ('priced_usage_events', 'unpriced_usage_events', 'usd', 'cny'))

    def counters(key, fields, nullable=False):
        return {k: _count(v, nullable) for k, v in _object(row[key], fields).items()}

    return {
        **{key: _count(row[key]) for key in ('terminal_events', 'usage_events', 'rework_count', 'wasted_tool_calls')},
        **{key: _rate(row[key]) for key in ('success_rate', 'cache_hit_rate')},
        'duration_ms': {'count': _count(duration['count']),
                        **{key: _count(duration[key], True) for key in ('p50', 'p95')}},
        'tokens': counters('tokens', TOKEN_FIELDS, True),
        'token_reporting': counters('token_reporting', TOKEN_FIELDS),
        'process_coverage': counters('process_coverage', _COVERAGE),
        'outcomes': counters('outcomes', OUTCOMES),
        'manual_outcomes': counters('manual_outcomes', OUTCOMES),
        'cost': {**{k: _count(cost[k]) for k in ('priced_usage_events', 'unpriced_usage_events')},
                 **{k: _cost(cost[k]) for k in ('usd', 'cny')}},
    }


def _validate(artifact):
    artifact = _object(artifact, ('schema', 'selection', 'outcome_kind', 'pricing_fingerprint', 'baseline',
                                  'cohorts', 'cases'))
    if (artifact['schema'] != BENCHMARK or artifact['selection'] not in SELECTIONS or
            artifact['outcome_kind'] not in TERMINALS or not isinstance(artifact['cases'], list)):
        raise ValueError('unsupported benchmark artifact')
    if artifact['pricing_fingerprint'] is not None:
        _fingerprint(artifact['pricing_fingerprint'])
    # Case contents (including potentially edited assertions) are never echoed
    # by comparison. Only typed aggregate projections are returned.
    cohorts = {key: {_fingerprint(fp): _metrics(row) for fp, row in _object(by_fp).items()}
               for key, by_fp in _object(artifact['cohorts'], COHORTS).items()}
    return _metrics(artifact['baseline']), cohorts


def _delta(before, after, *, same_pricing):
    if before is None or after is None:
        return None

    def subtract(b, a):
        return a - b if a is not None and b is not None else None

    def keys(field, names):
        return {key: subtract(before[field][key], after[field][key]) for key in names}

    def currency(key):
        b, a = before['cost'][key], after['cost'][key]
        return format(Decimal(a) - Decimal(b), 'f') if same_pricing and a is not None and b is not None else None

    return {
        **{key: subtract(before[key], after[key]) for key in (
            'success_rate', 'rework_count', 'wasted_tool_calls', 'cache_hit_rate')},
        'duration_ms': keys('duration_ms', ('p50', 'p95')),
        'tokens': keys('tokens', TOKEN_FIELDS),
        'cost': {key: currency(key) for key in ('usd', 'cny')},
    }


def compare_benchmarks(before, after):
    """Compare matching fingerprints, with explicit missing sides and no imputation."""
    first, first_cohorts = _validate(before)
    second, second_cohorts = _validate(after)
    if (before['selection'], before['outcome_kind']) != (after['selection'], after['outcome_kind']):
        raise ValueError('benchmark selection and outcome kind must match')
    same_pricing = (before['pricing_fingerprint'] is not None and
                    before['pricing_fingerprint'] == after['pricing_fingerprint'])

    def difference(b, a):
        return {'before': b, 'after': a, 'delta': _delta(b, a, same_pricing=same_pricing)}

    case_counts = {'before': len(before['cases']), 'after': len(after['cases'])}
    overall = difference(first, second)
    if not all(case_counts.values()):
        overall['delta'] = None
    return {'schema': COMPARISON, 'selection': before['selection'], 'outcome_kind': before['outcome_kind'],
            'same_pricing': same_pricing, 'case_counts': case_counts, 'overall': overall,
            'cohorts': {key: [{'fingerprint': fp,
                               **difference(first_cohorts[key].get(fp), second_cohorts[key].get(fp))}
                              for fp in sorted(first_cohorts[key].keys() | second_cohorts[key].keys())]
                        for key in COHORTS}}
