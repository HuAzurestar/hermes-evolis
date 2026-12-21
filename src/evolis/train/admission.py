"""Keep legacy Fleet admission and ejection consistent with native board ownership."""

from dataclasses import asdict
from uuid import UUID

from ..connectors.git.workspace import EVOLIS_REPO  # noqa: TID252 - relocatable Hermes payload
from ..connectors.multica.multica_intake import binding  # noqa: TID252 - relocatable Hermes payload
from ..core.run_store import RunStore  # noqa: TID252 - relocatable Hermes payload
from ..core.workflow import read_workflow_definition  # noqa: TID252 - relocatable Hermes payload
from ..storage.train_queue import QueueChanged  # noqa: TID252 - relocatable Hermes payload
from .graph import HEAT, PROMOTE, assembly, digest, project

__all__ = ['require_legacy_eject', 'require_single', 'single']


def _identity(root, key):
    run = RunStore(root).read(key)
    issue = binding(run) or {}
    if (run['run_id'] != key or run['definition']['id'] != HEAT or run.get('execution_scope', {}).get('review_only')
            or issue.get('repository') != EVOLIS_REPO or set(run['task_states'].values()) != {'S'}):
        raise QueueChanged('source_scope_changed')
    for field in ('project_id', 'issue_id'):
        if str(UUID(issue[field])) != issue[field]:
            raise QueueChanged('unknown_source_identity')
    return issue, digest(run['definition'])


def _managed(root, nodes, key):
    issue, definition = _identity(root, key)
    linked = [n for n in nodes if n['run_id'] == key]
    matching = [n for n in nodes if n['issue_id'] == issue['issue_id']]
    if not linked and not matching:
        return False
    if (len(linked) != 1 or linked[0] not in matching or linked[0]['workflow_id'] != HEAT
            or linked[0]['definition_digest'] != definition or linked[0]['project_id'] != issue['project_id']):
        raise QueueChanged('ambiguous_source_binding')
    return True


def require_legacy_eject(database, nodes, keys):
    """On a mixed board only a positively identified, unrelated delivery is legacy."""
    if database.name != 'storage.sqlite3' or database.parent.name != 'evolis':
        raise QueueChanged('unknown_source_identity')
    try:
        if any(n['run_id'] in keys for n in nodes) or any(
                _managed(database.parent.parent, nodes, key) for key in keys):
            raise QueueChanged('native_disposition_required')
    except (AttributeError, KeyError, OSError, TypeError, ValueError) as exc:
        raise QueueChanged('unknown_source_identity') from exc


def _check_plan(root, nodes, queue, key):
    sources = {n.run_id: n for n in queue.state.nodes if not n.placeholder}
    rows = project(nodes, sources, None, paused=queue.state.paused)
    promotions = [n for n in rows if n['workflow_id'] == PROMOTE and n['source_run_id'] == key]
    if len(promotions) != 1 or not promotions[0]['eligibility']['eligible']:
        raise QueueChanged('promotion_not_ready')
    if promotions[0]['definition_digest'] != digest(asdict(read_workflow_definition(root, PROMOTE))):
        raise QueueChanged('promotion_definition_changed')
    batches = assembly(rows, sources, {'paused': False}, None, queue.state.max_pack_size)
    first = tuple(car['source_run_id'] for car in batches[0]['cars']) if batches else ()
    if first != (key,) or queue.plan.batches[:1] != (first,):
        raise QueueChanged('conflicting_train_plans')


def require_single(root, nodes, queue, key):
    if not _managed(root, nodes, key):
        raise QueueChanged('unmanaged_source')
    _check_plan(root, nodes, queue, key)


def single(root, fleet, revision, key) -> int:
    """Return the board edit fence for the storage transaction, including an absent board."""
    if fleet.storage.target != 'develop':
        return 0
    state = fleet.storage.snapshot(require_schema=True)
    queue = fleet.decode(state['queue'], state['inbox'])
    if queue.revision != revision or queue.state.paused:
        raise QueueChanged('Train queue or dispatch changed; reload before continuing')
    board = state['board']
    try:
        # Without declarations the exact pinned Fleet remains authoritative. On mixed boards
        # only a positively identified, unrelated delivery may use that legacy route.
        if board['nodes'] and _managed(root, board['nodes'], key):
            _check_plan(root, board['nodes'], queue, key)
    except (AttributeError, KeyError, OSError, TypeError, ValueError) as exc:
        raise QueueChanged('unknown_source_identity') from exc
    return board.get('last_edit', 0)
