"""Build a local, redacted Benchmark candidate from one v1 trajectory."""

import json
import re
from collections.abc import Iterable
from datetime import timedelta

from evolis.core.secrets.redaction import JsonValue, erase_exact
from evolis.ports.trajectory import TrajectoryStore

__all__ = ['CANDIDATE_SCHEMA', 'export_benchmark_candidate']

CANDIDATE_SCHEMA = 'evolis.benchmark_candidate/v1'
_MILLISECOND = timedelta(milliseconds=1)
_PATH = re.compile(
    r'''(?ix)(?:\bfile:(?://)?|(?<![\w/])(?:~[\\/]|/(?:Users|home|root|private|tmp|var|run/secrets|mnt|Volumes)/'''
    r'''|[a-z]:[\\/]|\\\\)|(?<![\w.])\.(?:ssh|aws|gnupg)[\\/]|(?<![\w.])\.env(?:\.[\w.-]+)?\b)'''
)
_TOKEN = re.compile(
    r'\b(?:sk-(?:proj-|ant-)?[\w-]{16,}|gh[pousr]_[a-zA-Z0-9]{16,}|github_pat_\w{16,}|'
    r'mul_[\w-]{12,}|xox[baprs]-[a-zA-Z0-9-]{12,}|(?:AKIA|ASIA)[A-Z0-9]{16}|'
    r'eyJ[\w-]+\.eyJ[\w-]+\.[\w-]+)\b',
)
_CREDENTIAL = re.compile(
    r'(?i)\b(?:bearer\s+\S+|(?:password|passwd|secret|token|credentials?|api[-_]?key|authorization|'
    r'cookie)\s*[:=]\s*\S+)|://[^\s/@]+:[^\s/@]+@|-----BEGIN [A-Z ]*PRIVATE KEY-----',
)
_MASK = '[REDACTED]'


def _scrub_text(value: str) -> str:
    # Mask the entire scalar; paths with spaces or partially matched tokens
    # should not retain their suffixes.
    return _MASK if _PATH.search(value) or _TOKEN.search(value) or _CREDENTIAL.search(value) else value


def _scrub_regex(value: JsonValue) -> JsonValue:
    if isinstance(value, str):
        return _scrub_text(value)
    if isinstance(value, list):
        return [_scrub_regex(item) for item in value]
    if isinstance(value, dict):
        result: dict[str, JsonValue] = {}
        for key, item in value.items():
            new_key = _scrub_text(key)
            if new_key in result:
                raise ValueError('Benchmark keys collide after redaction.')
            result[new_key] = _scrub_regex(item)
        return result
    return value


def _project(source: TrajectoryStore, run_id: str, literals: tuple[str, ...]) -> JsonValue:
    header = source.read_header(run_id)
    if header is None or header.run_id != run_id:
        raise ValueError('No matching Benchmark source Run.')
    # Consume envelopes only. Never resolve snapshots, payloads, or legacy logs.
    events = sorted(source.iter_events(run_id), key=lambda event: event.ts)
    if not events or any(event.run_id != run_id for event in events):
        raise ValueError('No matching Benchmark source events.')

    origin = events[0].ts
    rows: list[JsonValue] = []
    for event in events:
        row: dict[str, JsonValue] = {
            'event_type': _redact(event.event_type, literals),
            'offset_ms': (event.ts - origin) // _MILLISECOND,
        }
        for key, value in (('duration_ms', event.duration_ms), ('error_class', event.error_class),
                           ('friction_code', event.friction_code)):
            if value is not None:
                row[key] = value
        rows.append(row)
    return {
        'schema': CANDIDATE_SCHEMA,
        'asset_fingerprints': _redact(dict(header.experiment_vector.fingerprints), literals),
        'events': rows,
    }


def _redact(value: JsonValue, literals: tuple[str, ...]) -> JsonValue:
    # Check both before and after literal deletion, which can hide an original
    # pattern or join fragments into a new one.
    return _scrub_regex(erase_exact(_scrub_regex(value), literals))


def export_benchmark_candidate(source: TrajectoryStore, run_id: str, *, credentials: Iterable[str]) -> str:
    """Return a complete, double-redacted document; do not write or publish it.

    The caller must supply a trusted credential source for the selected Run.
    Credential lookup and all redaction must succeed before releasing any bytes.
    """
    # Keep fixed schema keys/enums intact; suppress the candidate if a literal
    # matches one of those constants or survives as a numeric/encoded value.
    literals = tuple(credentials)
    scrubbed = _project(source, run_id, literals)
    if erase_exact(scrubbed, literals) != scrubbed:
        raise ValueError('Benchmark redaction could not be verified.')
    output = json.dumps(scrubbed, ensure_ascii=True, indent=2, sort_keys=True, allow_nan=False) + '\n'
    if any(literal and literal in output for literal in literals):
        raise ValueError('Benchmark redaction could not be verified.')
    return output
