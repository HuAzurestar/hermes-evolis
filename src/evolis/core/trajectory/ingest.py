"""Shared v1 observation ingestion for already attributed host events."""

from evolis.core.cost.catalog import PackagedCostCatalog
from evolis.ports.trajectory import TrajectoryEvent, TrajectoryStore

__all__ = ['ingest_host_event']

_HOST_RUNTIMES = frozenset({'hermes', 'claude_code', 'pi'})


def ingest_host_event(
    store: TrajectoryStore, *, run_id: str, host_runtime: str, event_json: str | bytes,
    catalog_provider: str | None = None,
) -> TrajectoryEvent:
    """Validate a normalized event and attribute it to trusted caller context.

    The adapter or assembly root must resolve the authenticated Run and runtime
    before calling this function. This is not an authorization API and does not
    import legacy trajectories or infer Run identity from a host session ID.
    Pass catalog_provider only if the adapter knows the published rates apply
    to the observed request; already reported cost takes precedence.
    """
    namespace, _, agent = host_runtime.partition(':')
    if host_runtime not in _HOST_RUNTIMES and (namespace != 'multica' or not agent.strip()):
        raise ValueError('Unsupported trajectory host runtime.')
    event = TrajectoryEvent.model_validate_json(event_json)
    if event.run_id != run_id or event.host_runtime != host_runtime:
        raise ValueError('Trajectory event does not match its Run or runtime context.')
    if catalog_provider is not None and event.model_id is not None and event.cost is None:
        cost = PackagedCostCatalog().price_usage(catalog_provider, event.model_id, event.tokens)
        if cost is not None:
            event = event.model_copy(update={'cost': cost})
    store.append_event(event)
    return event
