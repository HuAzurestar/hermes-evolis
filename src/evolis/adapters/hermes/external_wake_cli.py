"""Compatibility entry point for opt-in local External Await wakes.

The authorization recheck belongs to the caller. Gateway admission is not the
Evolis continuation consumption receipt. There is no CLI execution fallback.
"""

from ...core import config  # noqa: TID252 - Hermes loads the bundled plugin under its own namespace.
from .gateway_bridge import GatewayBridge

OPT_IN = 'EVOLIS_ALLOW_LOCAL_CLI_WAKE'


def _wake_enabled(enabled: bool | None, legacy_override: bool) -> bool:
    if enabled is not None:
        if legacy_override:
            config.legacy_env.warn_legacy_wake_env()
        return enabled
    # Preserve the exact legacy opt-in for callers outside the plugin.
    value = config.environment_value(OPT_IN)
    if value is not None:
        config.legacy_env.warn_legacy_wake_env()
    return value == '1'


def resume_local_session(profile_dir, session_id, text, *, enabled: bool | None = None, legacy_override: bool = False):
    """Submit only the opaque continuation wake via the existing local Gateway."""
    if not _wake_enabled(enabled, legacy_override):
        return {'status': 'disabled', 'reason': 'disabled'}
    return GatewayBridge(profile_dir).submit_wake(session_id, text)
