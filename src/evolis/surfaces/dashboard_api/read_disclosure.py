"""L1 and L2 projections over committed Run facts and independent preview metadata."""

from datetime import datetime, timezone
from typing import get_args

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
from evolis.surfaces.dashboard.dashboard_clarify import approval_expired, pending_clarify

from .read_common import aware_time, is_preview, safe_identifier, safe_text
from .read_session import session_context, session_fields

__all__ = ['get_blob_preview', 'get_run_milestones', 'get_run_summary']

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


def _session(views, snapshot):
    binding = (snapshot.get('control') or {}).get('binding') or {}
    if not binding.get('session_id'):
        return None
    fields = session_fields(binding, session_context(views))
    fields.pop('host_kind', None)  # L1 retains its existing session-link DTO.
    return RunSessionLink.model_validate(fields) if fields.get('resume_command') else None


def _safe_ref(ref: BlobRef) -> BlobRef:
    if ref.preview_head is None or safe_text(ref.preview_head) is not None:
        return ref
    return ref.model_copy(update={'preview_head': None, 'truncated': ref.byte_size > 0})


def get_run_summary(views, run_id, _params):
    snapshot = views.queries.run_snapshot(run_id)
    visible = not is_preview(views)
    refs, truncated = ProfileBlobStore(views.queries.root).refs(run_id) if visible else ([], False)
    return RunDisclosureSummary(run_id=run_id, workflow_id=safe_identifier(snapshot['definition']['id']) or 'workflow',
                                revision=snapshot['revision'], checkout_steps=_steps(snapshot),
                                approval=_approval(snapshot) if visible else None,
                                session=_session(views, snapshot) if visible else None,
                                blobs=[_safe_ref(ref) for ref in refs], blobs_truncated=truncated)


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
    views.queries.run_snapshot(run_id)
    ref = ProfileBlobStore(views.queries.root).ref(run_id, params['blob_id'])
    if ref is None:
        raise QueryNotFound('Blob preview not found.')
    ref = _safe_ref(ref)
    return BlobPreview(**ref.model_dump(), available=ref.preview_head is not None)
