"""Offline trajectory queries, annotation, and benchmark commands."""

import argparse
import json
import re
import sqlite3
import sys
from datetime import datetime, timezone
from decimal import Decimal, DecimalException
from importlib import import_module
from pathlib import Path

__all__ = ["load_pricing", "trajectory_command", "trajectory_parser"]

def trajectory_parser(commands, query_options, profile_options):
    group = commands.add_parser('trajectory', help='Query recorded Profile trajectories offline')
    sub = group.add_subparsers(dest='trajectory_action', required=True)
    timeline = sub.add_parser('timeline', parents=[query_options], help='Show events in chronological order')
    stats = sub.add_parser('stats', parents=[query_options], help='Summarize outcomes and model usage')
    annotate = sub.add_parser('annotate', parents=[query_options], help='Record a structured manual outcome')
    export = sub.add_parser('export-case', aliases=['export'], parents=[query_options],
                            help='Export a structure-only benchmark to stdout')
    compare = sub.add_parser('compare', parents=[query_options], help='Compare two local benchmark artifacts')
    compact = sub.add_parser('compact', parents=[query_options], help='Seal and compress local log segments')
    cohort = sub.add_parser('cohort', parents=[query_options], help='Compare observed Run cohorts (read-only)',
                            description='One Run per distinct exposure. Groups can overlap. Use full fingerprints '
                                        'from the report for candidate minus baseline within one workflow.')
    cohort.add_argument('--workflow', help='Exact workflow ID (required for comparisons)')
    cohort.add_argument('--group-by', choices=('task_guide_fp', 'asset_fp', 'model', 'runtime'),
                        default='task_guide_fp')
    cohort.add_argument('--asset', default='workflow', help='Fingerprint key for asset_fp, e.g. task, prompt or skill')
    cohort.add_argument('--baseline', metavar='FINGERPRINT')
    cohort.add_argument('--candidate', metavar='FINGERPRINT')
    for leaf in (timeline, stats, annotate, export, compact, cohort):
        profile_options(leaf)
        leaf.set_defaults(profile_parser=leaf)
    for leaf in (timeline, stats, export):
        leaf.add_argument('--start', help='Inclusive ISO 8601 timestamp with timezone')
        leaf.add_argument('--end', help='Exclusive ISO 8601 timestamp with timezone')
    for leaf in (timeline, stats):
        for field in ('event_id', 'trajectory_id', 'run_id', 'session_id', 'turn_id', 'track', 'kind',
                      'workflow', 'task', 'prompt', 'skill', 'tool', 'outcome', 'error_kind',
                      'provider', 'model', 'agent_runtime', 'claim_id', 'tool_call_id', 'api_request_id'):
            leaf.add_argument('--' + field.replace('_', '-'), help=f'Filter by exact {field}')
    timeline.add_argument('--raw', action='store_true',
                          help='Include stored redacted payloads in JSON (may contain sensitive text)')
    stats.add_argument('--outcome-kind', required=True, help='Single terminal event kind for outcome rates')
    stats.add_argument('--group-by', action='append', default=[], metavar='DIMENSION',
                       help='Group by an event dimension such as run_id or model (repeatable)')
    for leaf in (stats, export, cohort):
        leaf.add_argument('--pricing', type=Path, metavar='FILE',
                          help='Local JSON with a rates array (provider, model, and four billable token rates '
                               'in USD per million) and optional usd_to_cny')
    annotate.add_argument('--run-id', required=True)
    annotate.add_argument('--task', help='Observed Task name or full fingerprint; defaults to Run scope')
    annotate.add_argument('--outcome', choices=('ok', 'error', 'denied', 'blocked', 'interrupted'))
    annotate.add_argument('--outcome-label',
                          choices=('pass', 'ui_quality', 'prompt_drift', 'guide_mismatch', 'env_failure'))
    annotate.add_argument('--note', help='Local attribution note; not included in benchmark exports')
    annotate.add_argument('--author', help='Local annotator label; not included in benchmark exports')
    export.add_argument('case_run_id', nargs='?', metavar='run_id')
    export.add_argument('--run-id', help='Limit selection to one observed Run')
    export.add_argument('--selection', choices=('run', 'failed', 'rework'), default='run')
    export.add_argument('--outcome-kind', default='task.checkout',
                        choices=('task.checkout', 'task_tool.finished', 'turn.finished', 'tool.finished',
                                 'session.finished'))
    compare.add_argument('before', type=Path, metavar='BEFORE.json')
    compare.add_argument('after', type=Path, metavar='AFTER.json')
    return sub

def load_pricing(path, pricing_class):
    spec = json.loads(path.expanduser().read_text(encoding='utf-8'), parse_float=Decimal)
    if (not isinstance(spec, dict) or set(spec) - {'rates', 'usd_to_cny'} or
            not isinstance(spec.get('rates'), list)):
        raise ValueError('pricing needs a rates array and optional usd_to_cny')
    rates = {}
    for row in spec['rates']:
        if not isinstance(row, dict) or not all(isinstance(row.get(key), str) and row[key].strip()
                                                for key in ('provider', 'model')):
            raise ValueError('each pricing row needs a provider and model')
        pair = (row['provider'], row['model'])
        if pair in rates:
            raise ValueError('duplicate provider/model in pricing rates')
        rates[pair] = {key: value for key, value in row.items() if key not in ('provider', 'model')}
    return pricing_class(rates, usd_to_cny=spec.get('usd_to_cny'))


def _parse_time(value):
    # Python 3.10 does not accept Z in fromisoformat.
    moment = datetime.fromisoformat(value.removesuffix("Z") + "+00:00" if value.endswith("Z") else value)
    if moment.utcoffset() is None:
        raise ValueError("trajectory timestamps require a timezone")
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _trajectory_window(args, leaf: argparse.ArgumentParser):
    try:
        start, end = (_parse_time(value) if value is not None else None for value in (args.start, args.end))
    except (ValueError, OverflowError) as exc:
        leaf.error(f'invalid --start/--end: {exc}')
    if start is not None and end is not None and start > end:
        leaf.error('--start must not be after --end')
    return start, end


def trajectory_command(args, *, profile_root, on_missing):
    # Load Profile-dependent modules at command time so the source launcher can
    # still parse arguments and retry in its local environment on a missing dependency.
    try:
        trajectory = import_module('evolis.core.trajectory.trajectory')
        stats = import_module('evolis.core.trajectory.trajectory_stats')
    except ModuleNotFoundError as exc:
        return on_missing(exc)

    if args.trajectory_action in ('annotate', 'export-case', 'export', 'compare', 'cohort'):
        return _trajectory_benchmark(args, profile_root, trajectory.TrajectoryStore, stats.Pricing)
    if args.trajectory_action == 'compact':
        return _compact(trajectory.TrajectoryStore(profile_root(args, args.profile_parser)))
    return _trajectory_read(args, profile_root, trajectory, stats)


def _cohort_table(report):
    fields = ('runs', 'success_rate', 'friction_free_first_pass_rate', 'friction_rate', 'friction_density',
              'rework_rate', 'mean_duration_ms', 'input_tokens', 'output_tokens', 'cache_read_tokens',
              'cache_write_tokens', 'cost_usd', 'human_decisions')
    lines = ['\t'.join(('workflow', report['group_by'], *fields))]

    def line(workflow, label, metrics):
        values = ['-' if metrics[k] is None else str(metrics[k]) for k in fields]
        return '\t'.join((json.dumps(workflow), label or '-', *values))

    for row in report['cohorts']:
        lines.append(line(row['workflow'], row['fingerprint'], row['metrics']))
    if comparison := report['comparison']:
        lines.append(line(comparison['workflow'], 'candidate-baseline', comparison['delta']))
    return '\n'.join(lines)


def _cohort(args, root, pricing_class):
    cohort = import_module('evolis.core.trajectory.trajectory_rsi_cohort')
    try:
        query = cohort.CohortQuery(workflow=args.workflow, group_by=args.group_by, asset=args.asset,
                                   baseline=args.baseline, candidate=args.candidate)
    except ValueError as exc:
        args.profile_parser.error(str(exc))
    pricing = load_pricing(args.pricing, pricing_class) if args.pricing is not None else None
    return cohort.cohort_report(root, query, pricing=pricing)


def _compact(store):
    try:
        segments, saved = store.compact()
    except (OSError, EOFError, ValueError, sqlite3.Error) as exc:
        sys.stderr.write(f'evolis trajectory compact: {exc}\n')
        return 1
    sys.stdout.write(json.dumps({'segments_compressed': segments, 'bytes_saved': saved}) + '\n')
    return 0


def _read_filters(args, trajectory):
    leaf = args.profile_parser
    dimensions = trajectory.INDEX_DIMENSIONS
    filters = {key: getattr(args, key) for key in (*dimensions, 'event_id') if getattr(args, key, None) is not None}
    for key, choices in (('track', trajectory.TRACKS), ('outcome', trajectory.OUTCOMES)):
        if key in filters and filters[key] not in choices:
            leaf.error(f'--{key} must be one of: {", ".join(sorted(choices))}')
    return filters


def _validate_stats(args, dimensions):
    leaf = args.profile_parser
    if not args.outcome_kind.strip():
        leaf.error('--outcome-kind must not be empty')
    if set(args.group_by) - set(dimensions) or len(set(args.group_by)) != len(args.group_by):
        leaf.error(f'--group-by requires unique dimensions: {", ".join(dimensions)}')


def _timeline_rows(events, *, raw, resolve_payload):
    rows = []
    for event in events:
        row = {key: value for key, value in event.items() if key not in ('payload', 'payload_ref')}
        if raw:
            row['payload'] = resolve_payload(event)
        rows.append(row)
    return rows


def _write_timeline(rows):
    if not rows:
        sys.stdout.write('No trajectory events matched.\n')
    for event in rows:
        tags = ' '.join(f'{key}={event[key]}' for key in ('tool', 'model', 'run_id') if event.get(key))
        fields = (*(event.get(key) for key in ('observed_at', 'track', 'kind', 'outcome', 'event_id', 'summary')),
                  tags or None)
        line = '\t'.join('-' if value is None else value if value.isprintable() else json.dumps(value)
                         for value in fields)
        sys.stdout.write(line + '\n')


def _trajectory_read(args, profile_root, trajectory, stats):
    action = args.trajectory_action
    leaf = args.profile_parser
    filters = _read_filters(args, trajectory)
    start, end = _trajectory_window(args, leaf)
    if action == 'stats':
        _validate_stats(args, trajectory.INDEX_DIMENSIONS)

    store = trajectory.TrajectoryStore(profile_root(args, leaf))
    try:
        events = store.events(start=start, end=end, **filters)
        if action == 'stats':
            pricing = load_pricing(args.pricing, stats.Pricing) if args.pricing is not None else None
            result = stats.summarize(events, outcome_kind=args.outcome_kind, group_by=args.group_by, pricing=pricing,
                                     resolve_payload=store.resolve_payload)
        else:
            rows = _timeline_rows(events, raw=args.raw, resolve_payload=store.resolve_payload)
            if not (args.json or args.raw):
                _write_timeline(rows)
                return 0
            result = {'events': rows}
    except (OSError, EOFError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error, DecimalException) as exc:
        sys.stderr.write(f'evolis trajectory {action}: could not read records: {exc}\n')
        return 1
    output = json.dumps({'schema': f'evolis.query.trajectory_{action}/v1', **result}, indent=None if args.json else 2)
    sys.stdout.write(output + '\n')
    return 0


def _read_benchmark(path):
    return json.loads(path.expanduser().read_text(encoding='utf-8'))


def _annotations(args, store, rsi):
    if args.outcome is not None or args.outcome_label is not None:
        event_id = rsi.annotate(store, run_id=args.run_id, outcome=args.outcome, task=args.task,
                                label=args.outcome_label, note=args.note, author=args.author)
        return {'schema': 'evolis.query.trajectory_annotation/v1', 'event_id': event_id}
    if args.note is not None or args.author is not None:
        raise rsi.AnnotationError('a note or author requires an outcome or outcome label')
    return {'schema': 'evolis.query.trajectory_annotations/v1',
            'annotations': rsi.annotations(store, run_id=args.run_id, task=args.task)}


def _export_benchmark(args, root, store, pricing_class, rsi):
    runs_module = import_module('evolis.core.run_store')
    start, end = _trajectory_window(args, args.profile_parser)
    runs = runs_module.RunStore(root)

    def base_sha(run_id):
        if re.fullmatch(r'[0-9a-f]{32}', run_id):
            try:
                return (runs.read(run_id).get('workspace') or {}).get('base_sha')
            except FileNotFoundError:
                pass  # Imported or historical trajectory without its Run snapshot.
        return None

    if args.case_run_id and args.run_id and args.case_run_id != args.run_id:
        raise rsi.AnnotationError('positional Run ID and --run-id must match')
    requested_run = args.case_run_id or args.run_id
    filters = {'run_id': requested_run} if requested_run is not None else {}
    pricing = load_pricing(args.pricing, pricing_class) if args.pricing is not None else None
    return rsi.export_benchmark(store.events(start=start, end=end, **filters),
                                selection=args.selection, outcome_kind=args.outcome_kind, pricing=pricing,
                                resolve_payload=store.resolve_payload, base_sha=base_sha)


def _trajectory_benchmark(args, profile_root, store_class, pricing_class):
    rsi = import_module('evolis.core.trajectory.trajectory_rsi')
    action = args.trajectory_action
    try:
        if action == 'compare':
            result = rsi.compare_benchmarks(_read_benchmark(args.before), _read_benchmark(args.after))
        elif action == 'cohort':
            result = _cohort(args, profile_root(args, args.profile_parser), pricing_class)
        else:
            root = profile_root(args, args.profile_parser)
            store = store_class(root)
            if action == 'annotate':
                result = _annotations(args, store, rsi)
            else:
                result = _export_benchmark(args, root, store, pricing_class, rsi)
        output = (_cohort_table(result) if action == 'cohort' and not args.json
                  else json.dumps(result, indent=None if args.json else 2, allow_nan=False))
    except rsi.AnnotationError as exc:
        sys.stderr.write(f'evolis trajectory {action}: {exc}\n')
        return 1
    except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error, DecimalException,
            OverflowError, RecursionError):
        # Inputs and decoder/OS exceptions may include local paths or private labels.
        sys.stderr.write(f'evolis trajectory {action}: invalid or unreadable records\n')
        return 1
    sys.stdout.write(output + '\n')
    return 0
