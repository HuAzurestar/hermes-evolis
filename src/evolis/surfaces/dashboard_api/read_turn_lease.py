"""Read the Hermes host's authoritative leases without surfacing private holder identities."""

import json
import math
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

__all__ = ['turn_leases']

_HOLDER_PID = re.compile(r'(?:^|:)pid=([1-9][0-9]{0,9})(?::|$)')


def _verified_expiry(holder, expires):
    match = _HOLDER_PID.search(holder) if isinstance(holder, str) else None
    if match is None or not isinstance(expires, (int, float)) or not math.isfinite(expires):
        return None
    try:
        os.kill(int(match[1]), 0)  # POSIX existence check only; no signal delivered.
        return datetime.fromtimestamp(expires, timezone.utc)
    except (OSError, OverflowError, ValueError):
        return None


def turn_leases(root: Path, session_ids: set[str], now: datetime) -> dict[str, datetime]:
    if not session_ids or os.name != 'posix':
        return {}
    path = root / 'state.db'
    if path.is_symlink() or not path.is_file():
        return {}
    try:
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.005)) as db:
            rows = db.execute('''SELECT conversation_id, holder, expires_at FROM session_turn_leases
                WHERE conversation_id IN (SELECT value FROM json_each(?)) AND expires_at > ?''',
                              (json.dumps(sorted(session_ids)), now.timestamp()))
            return {session: at for session, holder, expires in rows
                    if (at := _verified_expiry(holder, expires)) is not None and at > now}
    except sqlite3.Error:
        # Non-Hermes Profiles, older hosts, and short SQLite lock waits return unknown.
        return {}
