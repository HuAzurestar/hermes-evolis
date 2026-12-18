"""Metadata-only spans from identity-checked Multica execution reads."""

from hashlib import sha256
import logging

from .multica_integration import _uuid
from ...core.run_store import _writer_lock
from ...core.trajectory.trajectory import TOKEN_FIELDS, TrajectoryStore, _time
from ...core.trajectory.trajectory_business import tags

# Retain the legacy logger name for existing filters and handlers.
_LOG = logging.getLogger(f'{__name__.rsplit(".", 3)[0]}.trajectory_multica')
_MAX_TIMESTAMP_CHARS = 64
_OUTCOMES = {
    'completed': 'ok', 'failed': 'error', 'timed_out': 'error',
    'cancelled': 'interrupted', 'canceled': 'interrupted',
    'interrupted': 'interrupted', 'terminated': 'interrupted',
}


def _count(value):
    return value if type(value) is int and 0 <= value <= 2**63 - 1 else None


def _timestamp(value):
    if isinstance(value, str) and len(value) <= _MAX_TIMESTAMP_CHARS:
        try:
            return _time(value)
        except (ValueError, OverflowError):
            pass
    return None


def record_child_span(profile, snapshot, task_name, run):
    """Record one terminal span per observed execution in a parent Run.

    Call only after matching the provider row to the original dispatch or
    review thread. This fact says nothing about the deliverable or Checkout.
    """
    status = run.get('status')
    if not isinstance(status, str) or status not in _OUTCOMES:
        return
    try:
        run_id = snapshot['run_id']
        ids = {key: run.get(field) for key, field in (
            ('role_run_id', 'id'), ('workspace_id', 'workspace_id'),
            ('child_issue_id', 'issue_id'), ('agent_id', 'agent_id'),
        )}
        if not all(_uuid(value) for value in ids.values()):
            return
        span_id = sha256(f'{run_id}:{ids["workspace_id"]}:{ids["role_run_id"]}'.encode()).hexdigest()
        payload = {**ids, 'task_name': task_name, 'provider_status': status}
        for field in ('runtime_id', 'trigger_comment_id'):
            if _uuid(run.get(field)):
                payload[field] = run[field]
        for field in ('started_at', 'completed_at', 'finished_at'):
            if stamp := _timestamp(run.get(field)):
                payload[field] = stamp
        # These are provider-reported span totals, never a billable LLM event.
        usage = run.get('total_token_usage')
        if not isinstance(usage, dict):
            usage = run.get('usage')
        usage = {key: _count(usage.get(key)) for key in TOKEN_FIELDS} if isinstance(usage, dict) else None
        payload.update(host_runtime=f'multica:{ids["agent_id"]}', cost_source='unavailable')
        binding = (snapshot.get('control') or {}).get('binding') or {}
        store = TrajectoryStore(profile)
        store.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Serialize the check and append across both manual reads and Await,
        # including different processes. JSONL remains the dedupe source.
        with _writer_lock(store.root / 'multica-child.lock'):
            if next(store.events(kind='child.span', trajectory_id=span_id), None) is None:
                store.append(track='evolis', kind='child.span', trajectory_id=span_id,
                             run_id=run_id, session_id=binding.get('session_id'), provider='multica',
                             outcome=_OUTCOMES[status], payload=payload, usage=usage,
                             duration_ms=_count(run.get('duration_ms')),
                             summary=f'Multica child execution: {status}', **tags(snapshot, task_name))
    except Exception:
        _LOG.warning('Could not record a Multica child span.')
