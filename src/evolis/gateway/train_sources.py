"""Profile-local Run connector and host observations for the Train source picker."""

import json
import re
from collections.abc import Callable
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Literal, Protocol, TypeVar

from evolis.contracts.train_sources import HostObservation, SourceCapabilities, SourceItem, SourcePage
from evolis.core.continuation_handoff import terminal_state
from evolis.core.run_events import read_observations
from evolis.core.run_store import RunStore, normalize_summary

__all__ = ['RunHostAdapter', 'candidate', 'inspect_run', 'resolve', 'run_identity', 'search']

_MAX_PAGE = 100
_REPO = 'HuAzurestar/hermes-evolis'
_IDENTITY = ('workspace_id', 'project_id', 'issue_id', 'repository', 'connection', 'connection_fingerprint')
_INVALID = (ValueError, KeyError, TypeError, AttributeError, StopIteration, FileNotFoundError, NotADirectoryError)
_Delivery = Literal['unknown', 'accepted', 'consumed', 'rejected']


def _digest(value: object) -> str:
    return sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def _receipt(events: list[dict], offer: dict, revision: int) -> _Delivery:
    owner = offer.get('candidate') or offer
    rows = [row for row in events if row.get('delivery_id') == offer['delivery_id']
            and row['kind'] in ('delivery_accepted', 'delivery_consumed', 'delivery_rejected')]
    if any(row['revision'] < revision or row.get('binding_id') != owner['binding_id']
           or row.get('task_name') != owner['task_name'] for row in rows):
        return 'unknown'
    kinds = {row['kind'] for row in rows}
    if 'delivery_rejected' in kinds:
        return 'rejected' if len(kinds) == 1 else 'unknown'
    if 'delivery_consumed' in kinds:
        origin = offer.get('origin_turn_id')
        if not origin or any(row.get('turn_id') == origin for row in rows if row['kind'] == 'delivery_consumed'):
            return 'unknown'
        return 'consumed'
    return 'accepted' if 'delivery_accepted' in kinds else 'unknown'


class RunHostAdapter:
    """Read receipts for the current binding only. Never infer a live session."""

    def __init__(self, root: Path):
        self.store = RunStore(root)

    def observe(self, run: dict) -> HostObservation:
        control = run.get('control') or {}
        binding = control.get('binding') or {}
        if any(not binding.get(k) or binding[k] == 'unknown' for k in ('binding_id', 'session_id')):
            return HostObservation(binding='unbound', delivery='unknown')
        delivery: _Delivery = 'unknown'
        for revision in range(run['revision'], 0, -1):
            row = run['decisions'][revision - 1]
            if row.get('kind') not in ('continuation_offer', 'external_operation_finished', 'await_operation'):
                continue
            owner = row.get('candidate') or row
            if (row.get('delivery_id') and owner.get('binding_id') == binding['binding_id']
                    and row.get('session_id', binding['session_id']) == binding['session_id']):
                try:
                    delivery = _receipt(read_observations(self.store, run), row, revision)
                except (OSError, ValueError, KeyError, TypeError):
                    delivery = 'unknown'
                break
        return HostObservation(binding='ended' if control.get('session_ended') else 'bound', delivery=delivery)


def _finished(row: dict, tool: str) -> bool:
    return (row.get('kind') == 'task_tool_finished' and row.get('tool_name') == tool and row.get('status') == 'ok'
            and not row.get('late_after_stop') and not row.get('late_after_takeover'))


def _issue(run: dict) -> dict:
    scope = run.get('execution_scope') or {}
    if (run['definition']['id'] != 'evolis-development' or scope.get('review_only')
            or run['task_states'].get('landing') != 'S' or terminal_state(run) != 'completed'
            or scope.get('repository', _REPO) != _REPO):
        raise ValueError('ineligible_run')
    issue, = [row['multica_binding'] for row in run['decisions'] if 'multica_binding' in row
              and _finished(row, 'evolis_multica_issue_bind')]
    frozen = scope.get('issue', issue)
    if (issue['repository'] != _REPO or not all(isinstance(issue[k], str) and issue[k].strip() for k in _IDENTITY)
            or any(issue.get(k) != frozen.get(k) for k in (*_IDENTITY, 'identifier'))):
        raise ValueError('invalid_source_binding')
    return issue


def _landing(rows: list[dict]) -> dict:
    checkout = next(row for row in reversed(rows) if row.get('kind') == 'checkout' and row.get('task_name') == 'landing'
                    and row.get('action') == 'success' and row.get('to') == 'S')
    key = checkout['metadata']['call_id']
    event, = [row for row in rows if key and row.get('kind') == 'task_tool_finished' and row.get('call_id') == key]
    if (not _finished(event, 'evolis_development_confirm_landing') or event['result']['ready'] is not True
            or event['result']['policy']['repository'] != _REPO or rows.index(event) >= rows.index(checkout)
            or not all(checkout[k] and event[k] == checkout[k] for k in ('task_name', 'claim_id', 'binding_id'))):
        raise ValueError('invalid_landing_receipt')
    return event['result']


def _tag(rows: list[dict], landing: dict) -> str:
    # Development records the planned tag at publication, not on the merge receipt.
    # It is only a candidate until dispatch checks the remote fixed tag and history.
    draft = next((row['result'] for row in reversed(rows) if _finished(row, 'evolis_development_collaborate')
                  and row.get('result', {}).get('state') == 'draft_published'), None)
    tag = landing.get('fixed_tag')
    if draft is not None:
        if any(draft[k] != landing[k] for k in ('head_sha', 'base_sha', 'pr_number', 'policy')):
            raise ValueError('stale_draft')
        if tag is not None and tag != draft['planned_tag']:
            raise ValueError('inconsistent_fixed_tag')
        tag = draft['planned_tag']
    branch = landing['policy']['base_branch']
    if (not tag or not re.fullmatch(r'release-[0-9]{14}-[0-9a-f]{3}', branch)
            or tag.split('.')[-2:] != branch.split('-')[1:]):
        raise ValueError('missing_fixed_tag')
    datetime.strptime(branch.split('-')[1], '%Y%m%d%H%M%S')
    return tag


def _snapshot(root: Path, run_id: str) -> dict:
    if not re.fullmatch('[a-f0-9]{32}', run_id):
        raise ValueError('invalid_run_id')
    path = root / 'evolis' / 'runs' / run_id / 'run.json'
    if not path.is_file() or path.resolve(strict=True) != path:
        raise ValueError('invalid_run_path')
    run = RunStore(root).read(run_id)
    if run['run_id'] != run_id:
        raise ValueError('invalid_run_id')
    return run


def run_identity(root: Path, run_id: str) -> dict:
    """Local display fields only; never expose the raw Run or use this as admission."""
    root = root.resolve()
    return _labels(root, _snapshot(root, run_id))


def _labels(root: Path, run: dict) -> dict:
    run_id = run['run_id']
    scope = run.get('execution_scope') or {}
    issue = scope.get('issue') or (run.get('control') or {}).get('development_issue') or {}
    details = (d['result'] for d in reversed(run['decisions']) if _finished(d, 'evolis_multica_issue_details'))
    title = next((row['issue_content']['title'] for row in details if row.get('issue_content', {}).get('title')
                  and issue.get('issue_id') and row.get('issue_id') == issue['issue_id']
                  and row.get('workspace_id') == issue.get('workspace_id')), None)
    return dict(number=issue.get('identifier') or run_id, project_id=issue.get('project_id'),
                title=normalize_summary(title or run.get('summary'), truncate=True) or run['definition']['id'],
                repository=scope.get('repository'), version=_digest([str(root.resolve()), run]))


def _read(root: Path, run_id: str) -> SourceItem:
    return _hot(root, _snapshot(root, run_id))


def inspect_run(root: Path, run_id: str) -> tuple[dict, SourceItem | None]:
    """Read display labels and hot-test eligibility from one committed revision."""
    run = _snapshot(root, run_id)
    labels = _labels(root, run)
    labels['timestamp'] = run.get('updated_at') or run.get('created_at')
    try:
        return labels, _hot(root, run)
    except _INVALID:
        return labels, None


def _hot(root: Path, run: dict) -> SourceItem:
    run_id = run['run_id']
    issue = _issue(run)
    if not isinstance(run['workspace']['repo_dir'], str) or not run['workspace']['repo_dir']:
        raise ValueError('missing_source_repository')
    landing = _landing(run['decisions'])
    identifier = issue.get('identifier', '')
    return SourceItem(kind='run', run_id=run_id, revision=run['revision'], workflow_id='evolis-development',
                      workspace_id=issue['workspace_id'], project_id=issue['project_id'], issue_id=issue['issue_id'],
                      identifier=identifier, title=normalize_summary(run.get('summary'), truncate=True) or identifier,
                      repository=_REPO, branch=landing['policy']['base_branch'], head=landing['merge_sha'],
                      fixed_tag=_tag(run['decisions'], landing), version=_digest([str(root), run]),
                      host=RunHostAdapter(root).observe(run))


def _matches(item: SourceItem, project: str, issue: str, keyword: str) -> bool:
    if project and project != item.project_id:
        return False
    if issue and issue not in (item.issue_id, item.identifier.casefold()):
        return False
    return any(keyword in value.casefold() for value in (item.run_id, item.project_id, item.issue_id, item.identifier,
                                                         item.title, item.repository, item.branch, item.fixed_tag,
                                                         item.head))


def _start(items: list[SourceItem], version: str, cursor: str) -> int:
    if not cursor:
        return 0
    for index, item in enumerate(items[:-1], 1):
        if cursor == _digest([version, item.run_id]):
            return index
    raise ValueError('invalid_source_cursor')


def _filters(*, project: str = '', issue: str = '', keyword: str = '') -> tuple[str, str, str]:
    return project.strip().casefold(), issue.strip().casefold(), keyword.strip().casefold()


def search(root: Path, *, cursor: str = '', limit: int = 25, **criteria: str) -> SourcePage:
    """Filter the whole local collection before paging; bind cursors to the query and its snapshot."""
    if type(limit) is not int or not 1 <= limit <= _MAX_PAGE:
        raise ValueError('invalid_source_limit')
    if not isinstance(cursor, str):
        raise ValueError('invalid_source_cursor')
    root = root.resolve()
    filters = _filters(**criteria)
    items: list[SourceItem] = []
    directory = root / 'evolis' / 'runs'
    if directory.resolve() != directory:
        raise ValueError('invalid_run_directory')
    for entry in sorted(directory.glob('*')):
        try:
            item = _read(root, entry.name)
        except _INVALID:
            continue
        if _matches(item, *filters):
            items.append(item)
    version = _digest([str(root), filters, [item.version for item in items]])
    start = _start(items, version, cursor)
    page = items[start:start + limit]
    more = _digest([version, page[-1].run_id]) if start + limit < len(items) else None
    capabilities = SourceCapabilities(search_scope='profile', sort='run_id', observe=True, wake=False, resume=False,
                                      revalidate=True)
    return SourcePage(items=page, next_cursor=more, source_version=version, capabilities=capabilities)


class _Pin(Protocol):
    @property
    def branch(self) -> str: ...
    @property
    def head(self) -> str: ...
    @property
    def fixed_tag(self) -> str | None: ...


class _Node(Protocol):
    @property
    def run_id(self) -> str: ...
    @property
    def status(self) -> str: ...
    def pinned_car(self) -> _Pin: ...


_NodeT = TypeVar('_NodeT', bound=_Node)


def _current(root: Path, run_id: str, version: str) -> SourceItem:
    try:
        item = _read(root, run_id)
    except _INVALID as exc:
        raise ValueError('train_source_changed') from exc
    if item.version != version:
        raise ValueError('train_source_changed')
    return item


def candidate(root: Path, run_id: str, version: str) -> tuple[SourceItem, str, str]:
    root = root.resolve()
    run = _snapshot(root, run_id)
    item = _hot(root, run)
    if item.version != version:
        raise ValueError('train_source_changed')
    issue = _issue(run)
    return item, issue['connection'], issue['connection_fingerprint']


def resolve(root: Path, run_id: str, version: str, *, register_source: Callable[[Path, str, str], _NodeT]) -> _NodeT:
    """The control layer supplies dispatch.register_source; Gateway must not import L3."""
    root = root.resolve()
    item = _current(root, run_id, version)
    node = register_source(root, 'develop', run_id)
    if node.run_id != run_id or node.status != 'completed':
        raise ValueError('train_source_not_completed')
    car = node.pinned_car()
    if (car.branch, car.head, car.fixed_tag) != (item.branch, item.head, item.fixed_tag):
        raise ValueError('train_source_pin_changed')
    _current(root, run_id, version)
    return node
