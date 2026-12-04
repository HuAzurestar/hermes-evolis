"""Shared deprecation notice for the frozen dotenv compatibility paths."""

import logging
from threading import Event, Lock

__all__ = ['warn_legacy_env']

_lock = Lock()
_warned = Event()


def warn_legacy_env():
    """Emit a single, value-free notice per process, including concurrent use."""
    with _lock:
        if _warned.is_set():
            return
        _warned.set()
    logging.getLogger(__name__).warning(
        'Legacy Evolis .env configuration is deprecated and will be removed in v0.5. '
        'Use `evolis config migrate` to migrate it (available with the v0.4 configuration rollout).'
    )
