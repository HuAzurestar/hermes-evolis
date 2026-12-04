"""Run snapshot and append-only audit APIs; transaction ownership is the caller's."""

import json


def save_run(conn, snapshot):
    """Insert or advance a complete snapshot without rolling a Run backward."""
    run_id, revision = snapshot['run_id'], snapshot['revision']
    if not isinstance(run_id, str) or not run_id or type(revision) is not int or revision < 0:
        raise ValueError('Invalid Run identity or revision')
    cursor = conn.execute(
        """INSERT INTO run_state (run_id, revision, snapshot_json) VALUES (?, ?, ?)
           ON CONFLICT(run_id) DO UPDATE SET revision = excluded.revision,
           snapshot_json = excluded.snapshot_json WHERE excluded.revision > run_state.revision""",
        (run_id, revision, json.dumps(snapshot, allow_nan=False)),
    )
    return cursor.rowcount == 1


def load_run(conn, run_id):
    row = conn.execute('SELECT snapshot_json FROM run_state WHERE run_id = ?', (run_id,)).fetchone()
    return json.loads(row[0]) if row else None


def append_audit(conn, event_type, *, actor, run_id=None, details=None, blob_sha=None):
    """Append an audit event; callers must not include secrets in event details."""
    cursor = conn.execute(
        'INSERT INTO audit_events (event_type, actor, run_id, details_json, blob_sha) VALUES (?, ?, ?, ?, ?)',
        (event_type, actor, run_id, json.dumps({} if details is None else details, allow_nan=False), blob_sha),
    )
    event_id = cursor.lastrowid
    assert event_id is not None
    return event_id
