"""Ingest caller-attributed daemon observations through the existing v1 contract."""

import json
from pathlib import Path

from evolis.ports.trajectory import TrajectoryEvent

from .v1_store import SQLiteTrajectoryStore

__all__ = ['ingest_daemon_event']


def ingest_daemon_event(profile_root: Path, payload: dict[str, object]) -> dict[str, object]:
    """Append a normalized v1 event to a previously registered trajectory Run.

    The caller must establish attribution, allowlist metadata, and provide the
    existing JSON-ready TrajectoryEvent envelope. Do not pass raw RPC params.
    This does not authenticate clients, discover Runs, or apply decisions.
    """
    try:
        data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode('utf-8')
        event = TrajectoryEvent.model_validate_json(data)
    except (TypeError, ValueError, RecursionError):
        pass
    else:
        store = SQLiteTrajectoryStore.for_profile(profile_root)
        if store.append_observation(event):
            return {'recorded': True}
        return {'recorded': False, 'reason': 'missing_run_header'}
    raise ValueError('Invalid v1 trajectory observation.')
