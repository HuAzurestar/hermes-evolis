"""L1 and L2 projections over committed Run facts and independent preview metadata."""

import sqlite3
from datetime import datetime, timezone
from typing import get_args

from pydantic import BaseModel
from starlette.responses import JSONResponse

from evolis.contracts.dashboard_disclosure import (
    MAX_MILESTONE_BYTES,
    BlobPreview,
    BlobRef,
    CheckoutMilestone,
    CheckoutStage,
    CheckoutStep,
    MilestonePage,
    RunApproval,
    RunDisclosureSummary,
    RunSessionLink,
    TaskState,
)
from evolis.core.query import QueryNotFound
from evolis.storage.blob_store import ProfileBlobStore
from evolis.storage.rollups import read_index, source_stamp
from evolis.surfaces.dashboard.dashboard_clarify import approval_expired, pending_clarify

from .read_common import aware_time, is_preview, safe_identifier, safe_text
from .read_session import session_context, session_fields

__all__ = ['disclosure_projection', 'get_blob_preview', 'get_run_milestones', 'get_run_summary']

_STAGES = frozenset(get_args(CheckoutStage))
_STATES = frozenset(get_args(TaskState))
_MAX_ROWS = 96
_LAST_EPOCH = 253402300800


def _checkout_stage(row):
    if row.get('kind') != 'checkout':
        return None
    stage = row.get('action')
    return stage if isinstance(stage, str) and stage in _STAGES else None


def _steps(snapshot):
    tasks = [task for node in snapshot['definition']['tasks'] if (task := safe_identifier(node['id']))]
    remaining = set(tasks)
    latest = {}
    for revision in range(snapshot['revision'], 0, -1):
        if not remaining:
            break
        row = snapshot['decisions'][revision - 1]
        if (stage := _checkout_stage(row)) and isinstance(task := row.get('task_name'), str) and task in remaining:
            latest[task] = stage, revision
            remaining.remove(task)
    result = []
    for task in tasks:
        stage, revision = latest.get(task, (None, None))
        result.append(CheckoutStep(task_name=task, state=snapshot['task_states'][task],
                                   stage=stage, checkout_revision=revision))
    return result


def _deadline(candidate):
    auth = candidate.get('authorization')
    expires = auth.get('expires') if isinstance(auth, dict) else None
    if isinstance(expires, (int, float)) and not isinstance(expires, bool) and 0 <= expires < _LAST_EPOCH:
        return datetime.fromtimestamp(expires, timezone.utc)
    return None


def _approval(snapshot):
    if not (pending := pending_clarify(snapshot)):
        return None
    wait, candidate = pending
    if not isinstance(candidate, dict):
        return None
    task = safe_identifier(wait.get('task_name'))
    head = safe_identifier(candidate.get('head_sha'), pattern=r'[0-9a-f]{40}')
    if task and head:
        return RunApproval(status='expired' if approval_expired(candidate) else 'pending', task_name=task,
                           candidate_head=head, expires_at=_deadline(candidate))
    return None


def _session(views, binding):
    if not binding.get('session_id'):
        return None
    fields = session_fields(binding, session_context(views))
    fields.pop('host_kind', None)  # L1 retains its existing session-link DTO.
    return RunSessionLink.model_validate(fields) if fields.get('resume_command') else None


def _safe_ref(ref: BlobRef) -> BlobRef:
    if ref.preview_head is None or safe_text(ref.preview_head) is not None:
        return ref
    return ref.model_copy(update={'preview_head': None, 'truncated': ref.byte_size > 0})


class _Projection(BaseModel, extra='forbid', strict=True):
    revision: int
    workflow_id: str
    steps: list[CheckoutStep]
    session_id: str | None
    route_prefix: str | None


def disclosure_projection(snapshot):
    # Approval state, URLs, commands and blob metadata are never cached. A
    # blocked Task needs live adjudication, including deadline expiry.
    if 'B' in snapshot['task_states'].values():
        return None
    binding = (snapshot.get('control') or {}).get('binding') or {}
    key = binding.get('session_key')
    prefix, _, route = key.partition(':') if isinstance(key, str) else ('', '', '')
    profile, separator, _ = route.partition(':')
    fields = session_fields(binding, (profile, None))
    trusted = bool(fields.get('resume_command'))
    workflow = safe_identifier(snapshot['definition']['id']) or 'workflow'
    return _Projection(revision=snapshot['revision'], workflow_id=workflow, steps=_steps(snapshot),
                       session_id=fields.get('session_id') if trusted else None,
                       route_prefix=f'{prefix}:{profile}{separator}' if trusted else None).model_dump_json()


def _indexed_projection(root, run_id):
    if not safe_identifier(run_id, pattern=r'[0-9a-f]{32}'):
        return None
    try:
        with read_index(root) as db:
            if db is None:
                return None
            row = db.execute('''SELECT r.revision, r.source, d.projection FROM runs_lite r
                JOIN run_disclosure d ON d.run_id=r.run_id AND d.source=r.source
                WHERE r.run_id=?''', (run_id,)).fetchone()
        if row and row['projection']:
            record = _Projection.model_validate_json(row['projection'])
            path = root / 'evolis' / 'runs' / run_id / 'run.json'
            if record.revision == row['revision'] and source_stamp(path.stat()) == row['source']:
                return record
    except (OSError, sqlite3.Error, ValueError, TypeError):
        pass  # Optional index, including pre-upgrade databases; never repair in GET.
    return None


def _with_blobs(summary, refs, truncated):
    # Escaped quotes can double the JSON cost of a valid 512-byte head.
    if not refs:
        summary.blobs_truncated = truncated
        return summary
    used = len(JSONResponse(summary.model_dump(mode='json')).body)
    for ref in refs:
        item = _safe_ref(ref)
        used += len(JSONResponse(item.model_dump(mode='json')).body) + bool(summary.blobs)
        if used > MAX_MILESTONE_BYTES:
            truncated = True
            break
        summary.blobs.append(item)
    summary.blobs_truncated = truncated
    return summary


def get_run_summary(views, run_id, _params):
    root = views.queries.root
    visible = not is_preview(views)
    if record := _indexed_projection(root, run_id):
        revision, workflow, steps = record.revision, record.workflow_id, record.steps
        binding = dict(session_id=record.session_id, session_key=record.route_prefix)
        approval = None
    else:
        snapshot = views.queries.run_snapshot(run_id)
        revision = snapshot['revision']
        workflow = safe_identifier(snapshot['definition']['id']) or 'workflow'
        steps = _steps(snapshot)
        binding = (snapshot.get('control') or {}).get('binding') or {}
        approval = _approval(snapshot) if visible else None
    summary = RunDisclosureSummary(run_id=run_id, workflow_id=workflow, revision=revision, checkout_steps=steps,
                                   approval=approval, session=_session(views, binding) if visible else None,
                                   blobs=[], blobs_truncated=False)
    return _with_blobs(summary, *ProfileBlobStore(root).refs(run_id)) if visible else summary


def _milestone(row, revision, stage):
    before, after = row.get('from'), row.get('to')
    if not all(isinstance(state, str) and state in _STATES for state in (before, after)):
        return None
    if not (task := safe_identifier(row.get('task_name'))):
        return None
    return CheckoutMilestone(revision=revision, task_name=task, stage=stage, state_before=before, state_after=after,
                             accepted=not (row.get('missing') or row.get('error')),
                             observed_at=aware_time(row.get('observed_at')))


def _rows(snapshot, stage, before_revision):
    decisions = snapshot['decisions']
    upper = len(decisions) if before_revision is None else min(len(decisions), before_revision - 1)
    for revision in range(upper, 0, -1):
        row = decisions[revision - 1]
        actual = _checkout_stage(row)
        if actual is not None and (stage is None or actual == stage) and (item := _milestone(row, revision, actual)):
            yield item


def get_run_milestones(views, run_id, params):
    snapshot = views.queries.run_snapshot(run_id)
    stage, before_revision = params.get('stage'), params.get('before_revision')
    page = MilestonePage(run_id=run_id, revision=snapshot['revision'], stage=stage, items=[],
                         next_before_revision=None, truncated=False)
    # Size via the same JSON renderer used by the API. Reserve room for the
    # continuation fields as the page grows; measure full UTF-8 body bytes.
    empty_size = len(JSONResponse(page.model_dump(mode='json')).body)
    used_bytes = empty_size + len(str(snapshot['revision'])) + 1
    for item in _rows(snapshot, stage, before_revision):
        addition = len(JSONResponse(item.model_dump(mode='json')).body) + bool(page.items)
        if len(page.items) >= _MAX_ROWS or used_bytes + addition > MAX_MILESTONE_BYTES:
            page.next_before_revision = page.items[-1].revision
            page.truncated = True
            break
        page.items.append(item)
        used_bytes += addition
    return page


def get_blob_preview(views, run_id, params):
    if is_preview(views):
        raise QueryNotFound('Blob preview not found.')
    if _indexed_projection(views.queries.root, run_id) is None:
        views.queries.run_snapshot(run_id)
    ref = ProfileBlobStore(views.queries.root).ref(run_id, params['blob_id'])
    if ref is None:
        raise QueryNotFound('Blob preview not found.')
    ref = _safe_ref(ref)
    return BlobPreview(**ref.model_dump(), available=ref.preview_head is not None)
