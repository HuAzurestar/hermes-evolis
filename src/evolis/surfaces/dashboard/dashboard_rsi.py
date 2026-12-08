"""RSI helpers for authorized Dashboard routes; no HTTP or Profile routing here."""

from html import escape
import json
import re
from secrets import compare_digest
import sqlite3
import unicodedata
from urllib.parse import parse_qs, urlencode

from ...core.query import Queries, QueryNotFound
from ...core.trajectory.trajectory import TrajectoryStore
from ...core.trajectory.trajectory_business import tags
from evolis.core.trajectory.trajectory_rsi import (
    ANNOTATION, AnnotationError, SELECTIONS, annotate, export_benchmark,
)

FEEDBACK_LABELS = ('pass', 'ui_quality', 'prompt_drift', 'guide_mismatch', 'env_failure')
MAX_NOTE_LENGTH = 240
MAX_FORM_BYTES = 4096
BENCHMARK_FILENAME = 'evolis-benchmark.json'


class FeedbackForbidden(ValueError):
    """An invalid CSRF token; do not reflect request data."""


def _target(root, run_id, task):
    if not isinstance(run_id, str) or not re.fullmatch(r'[0-9a-f]{32}', run_id):
        raise QueryNotFound('Run not found')
    run = Queries(root).run_snapshot(run_id)
    if task is not None:
        if not isinstance(task, str) or not any(node['id'] == task for node in run['definition']['tasks']):
            raise QueryNotFound('Task not found')
        task = tags(run, task)['task']
    return run, task


def _feedback_fields(data, token):
    if len(data) > MAX_FORM_BYTES:
        raise AnnotationError('Feedback form is too large')
    try:
        source = data.decode('ascii')
        if re.search(r'%(?![0-9a-fA-F]{2})', source):
            raise ValueError('Invalid escape')
        fields = parse_qs(source, keep_blank_values=True, strict_parsing=True, errors='strict', max_num_fields=3)
        if set(fields) - {'token', 'label', 'note'} or any(len(items) != 1 for items in fields.values()):
            raise ValueError('Invalid fields')
    except ValueError:
        raise AnnotationError('Invalid feedback form') from None
    supplied = fields.get('token', [''])[0]
    if not token or not supplied.isascii() or not compare_digest(supplied, token):
        raise FeedbackForbidden('Invalid feedback token')
    return fields.get('label', [''])[0], fields.get('note', [''])[0]


def _validate_feedback(label, note):
    if label not in FEEDBACK_LABELS:
        raise AnnotationError('Choose a supported feedback label')
    if len(note) > MAX_NOTE_LENGTH or any(unicodedata.category(char) in {'Cc', 'Cs', 'Zl', 'Zp'} for char in note):
        raise AnnotationError(f'Use a single line of at most {MAX_NOTE_LENGTH} characters')
    return note.strip() or None


def submit_feedback(root, run_id, data, *, token, task=None):
    """Append an RSI observation, never a Run decision. Caller must gate POST/origin.

    `token` is the server's ASCII CSRF secret. The Run/Task comes exclusively
    from the authorized route, not the form. TrajectoryStore.append owns the
    cross-process writer lock for its log and derived index.
    """
    label, note = _feedback_fields(data, token)
    return record_feedback(root, run_id, label=label, note=note, task=task)


def record_feedback(root, run_id, *, label, note, task=None):
    note = _validate_feedback(label, note)
    _, version = _target(root, run_id, task)
    return annotate(TrajectoryStore(root), run_id=run_id, task=version, outcome=None, label=label, note=note)


def feedback_history(root, run_id, *, task=None):
    _, version = _target(root, run_id, task)
    store = TrajectoryStore(root)
    rows = []
    for event in store.recent_committed_events(run_id, 'evolis', ANNOTATION, version, limit=10):
        payload = store.resolve_payload(event) or {}
        rows.append({'event_id': event['event_id'], 'label': payload.get('outcome_label') or event['outcome'],
                     'note': payload.get('note')})
    return rows


def _text(value):
    return escape(str(value).encode('utf-8', 'backslashreplace').decode('utf-8'))


def render_feedback(root, run_id, *, action, token=None, task=None):
    """Render local history with an optional form. Paths must be server-built."""
    try:
        rows = feedback_history(root, run_id, task=task)
    except (OSError, sqlite3.Error, ValueError):
        return '<section id="rsi-feedback"><h2>RSI feedback</h2><p>Feedback records are unavailable.</p></section>'
    entries = ''.join(
        f'<li><strong>{_text(row["label"])}</strong>'
        + (f' — {_text(row["note"])}' if row['note'] else '') + '</li>'
        for row in rows)
    body = '<section id="rsi-feedback"><h2>RSI feedback</h2>'
    body += '<ul>' + entries + '</ul>' if entries else '<p>No feedback recorded for this target.</p>'
    if token:
        options = ''.join(f'<option value="{label}">{label}</option>' for label in FEEDBACK_LABELS)
        body += (f'<form class="controls" method="post" action="{_text(action)}">'
                 f'<input type="hidden" name="token" value="{_text(token)}">'
                 '<label>Feedback label<select name="label" required><option value="">Choose a label</option>'
                 f'{options}</select></label>'
                 f'<label>Reason (optional)<input name="note" maxlength="{MAX_NOTE_LENGTH}"></label>'
                 '<p>Notes are stored locally. Do not include credentials.</p>'
                 '<button type="submit">Save feedback</button></form>')
    return body + '</section>'


def render_bad_case_links(path):
    """Link to a server-built, scoped benchmark preview path."""
    rework = path + '?' + urlencode({'selection': 'rework'})
    return (f'<p><a href="{_text(path)}">Preview failed cases</a> · '
            f'<a href="{_text(rework)}">Preview rework cases</a></p>')


def benchmark(root, run_id, *, selection='failed', task=None):
    """Build the same structure-only JSON for preview and download.

    Scope to the committed Run (and exact frozen Task version if requested).
    Indexed metadata supplies checkout actions without loading private payloads
    or blobs. A legacy action absent from the index remains unknown.
    """
    if selection not in SELECTIONS:
        raise AnnotationError('Unsupported benchmark selection')
    run, version = _target(root, run_id, task)
    filters = {'run_id': run_id}
    if version is not None:
        filters['task'] = version
    return export_benchmark(
        TrajectoryStore(root).metadata_events(committed=True, **filters),
        selection=selection, outcome_kind='task.checkout',
        base_sha=lambda _: (run.get('workspace') or {}).get('base_sha'),
    )


def benchmark_bytes(root, run_id, *, selection='failed', task=None):
    result = benchmark(root, run_id, selection=selection, task=task)
    return (json.dumps(result, ensure_ascii=True, indent=2, allow_nan=False) + '\n').encode('ascii')


def render_bad_case_preview(data, *, download_path):
    """Render only bytes generated by benchmark_bytes, not user-supplied JSON."""
    if not json.loads(data)['cases']:
        return '<p>No matching benchmark cases for this target.</p>'
    return ('<p>Structure-only benchmark. Raw IDs, conversation, tool data and feedback notes are omitted.</p>'
            f'<p><a href="{_text(download_path)}">Download benchmark JSON</a></p>'
            f'<pre>{_text(data.decode("ascii"))}</pre>')
