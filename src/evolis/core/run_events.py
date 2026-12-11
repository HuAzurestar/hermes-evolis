"""Persist confirmed main-session Hook observations independently of Checkout revisions."""

from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
from typing import cast
from uuid import uuid4

from .run_store import _publish, _writer_lock


def record_hook(binding_service, caller, facts):
    snapshot = binding_service.bound_run(caller)
    binding = snapshot['control']['binding']
    task_name = next((name for name, state in snapshot['task_states'].items()
                      if state == 'R'), None)
    timestamp = datetime.now(timezone.utc).isoformat(timespec='microseconds')
    event = {**facts, 'source': 'hermes', 'kind': 'hook', 'observed_at': timestamp,
             'revision': snapshot['revision'], 'binding_id': binding['binding_id'],
             'task_name': task_name}
    directory = binding_service.store._path(snapshot['run_id']).parent / 'events'
    directory.mkdir(exist_ok=True)
    _publish(directory / f'{uuid4().hex}.json', event)


DELIVERY_KINDS = frozenset(("delivery_accepted", "delivery_consumed", "delivery_rejected", "continuation_paused"))
TUI_CONTROL_KINDS = frozenset(('tui_control_requested', 'tui_control_receipt'))
TUI_CONTROL_FIELDS = ('operation_id', 'revision', 'binding_id', 'tui_session_id', 'action',
                      'route', 'host_status', 'consumption', 'execution_allowed',
                      'host_interrupt', 'tool_outcome', 'changed', 'execution_generation')


def record_tui_control(store, facts, *, kind):
    event = {key: facts[key] for key in TUI_CONTROL_FIELDS if key in facts}
    event.update(kind=kind, source='local_cli', task_name=None,
                 observed_at=datetime.now(timezone.utc).isoformat(timespec='microseconds'))
    directory = store._path(facts['run_id']).parent / 'events'
    directory.mkdir(exist_ok=True)
    _publish(directory / f'{uuid4().hex}.json', event)


def record_delivery(store, snapshot, offer, kind, turn_id):
    candidate = offer['candidate']
    event = {'source': 'hermes', 'kind': kind, 'revision': snapshot['revision'],
             'observed_at': datetime.now(timezone.utc).isoformat(timespec='microseconds'),
             'delivery_id': offer['delivery_id'], 'turn_id': turn_id,
             'binding_id': candidate['binding_id'], 'task_name': candidate['task_name']}
    if kind == 'continuation_paused':
        event['reason'] = 'same_missing_action_without_confirmed_progress'
    directory = store._path(snapshot['run_id']).parent / 'events'
    directory.mkdir(exist_ok=True)
    key = sha256(f'{offer["delivery_id"]}:{kind}'.encode('ascii')).hexdigest()[:32]
    path = directory / f'{key}.json'
    with _writer_lock(directory / 'delivery.lock'):
        if path.exists():
            return False
        _publish(path, event)
        return True


def read_delivery_observations(profile_root: Path, run_id: str, revision: int,
                               delivery_id: str) -> list[dict[str, object]]:
    """Read only a known delivery's receipts, never enumerate the observation directory."""
    if not re.fullmatch(r'[0-9a-f]{32}', run_id):
        raise ValueError('invalid Run ID')
    directory = profile_root / 'evolis' / 'runs' / run_id / 'events'
    result: list[dict[str, object]] = []
    for kind in ('delivery_accepted', 'delivery_consumed', 'delivery_rejected'):
        key = sha256(f'{delivery_id}:{kind}'.encode('ascii')).hexdigest()[:32]
        path = directory / f'{key}.json'
        try:
            decoded: object = json.loads(path.read_bytes().decode('utf-8'))
        except FileNotFoundError:
            continue
        if not isinstance(decoded, dict):
            continue
        event = cast('dict[str, object]', decoded)
        observed_revision = event.get('revision')
        if (event.get('kind') != kind or event.get('source') != 'hermes' or event.get('delivery_id') != delivery_id
                or type(observed_revision) is not int or not 0 <= observed_revision <= revision):
            continue
        required = ('binding_id', 'turn_id') if kind == 'delivery_consumed' else ('binding_id',)
        if not all(_confirmed_id(event.get(name)) for name in required):
            continue
        result.append({name: event.get(name) for name in ('kind', 'delivery_id', 'binding_id', 'task_name')})
    return result


def _confirmed_id(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and value != 'unknown'


def continuation_revoked(snapshot, observation):
    """Only the consumed offer's generation matters, not later Run progress."""
    stop = (snapshot.get('control') or {}).get('stop_revision')
    if stop is None:
        return False
    return not any(record.get('delivery_id') == observation['delivery_id']
                   and ((record.get('kind') == 'continuation_offer'
                         and record['candidate'].get('stop_revision') == stop)
                        or (record.get('kind') in ('external_operation_finished', 'await_operation')
                            and record.get('stop_revision') == stop))
                   for record in snapshot['decisions'])


def read_observations(store, snapshot):
    """Ignore staging files and observations newer than the chosen snapshot."""
    directory = store._path(snapshot['run_id']).parent / 'events'
    try:
        entries = sorted(directory.iterdir())
    except FileNotFoundError:
        return []
    result = []
    for path in entries:
        if not re.fullmatch(r'[0-9a-f]{32}\.json', path.name):
            continue
        try:
            event = json.loads(path.read_bytes().decode('utf-8'))
            kind = event['kind']
            source = 'local_cli' if kind in TUI_CONTROL_KINDS else 'hermes'
            if (event['source'] != source or type(event['revision']) is not int
                    or event['revision'] < 0 or not isinstance(event['observed_at'], str)):
                raise ValueError('invalid Run observation')
            if kind == 'hook':
                if not isinstance(event['hook'], str):
                    raise ValueError('invalid Hook event')
            elif kind in DELIVERY_KINDS:
                required = ['delivery_id', 'binding_id']
                if kind == 'delivery_consumed':
                    required.append('turn_id')
                if any(not isinstance(event.get(key), str) or not event[key].strip()
                       or event[key] == 'unknown' for key in required):
                    raise ValueError('delivery observation lacks a confirmed identifier')
                task = event.get('task_name')
                if task is not None and task not in snapshot['task_states']:
                    raise ValueError('unknown delivery Task')
                # This is a read model. Do not surface routing keys, prompt text or other raw host fields.
                fields = ('source', 'kind', 'revision', 'observed_at', 'task_name',
                          'delivery_id', 'binding_id', 'turn_id')
                if kind == 'continuation_paused':
                    fields += ('reason',)
                event = {key: event.get(key) for key in fields}
            elif kind in TUI_CONTROL_KINDS:
                if not re.fullmatch(r'[0-9a-f]{32}', event['operation_id']):
                    raise ValueError('invalid TUI operation ID')
                event = {key: value for key, value in event.items()
                         if key in (*TUI_CONTROL_FIELDS, 'kind', 'source', 'task_name', 'observed_at')}
            else:
                raise ValueError('unknown Run observation kind')
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(f'invalid committed event {path}: {exc}') from exc
        if event['revision'] <= snapshot['revision']:
            result.append({**event, 'event_id': path.stem})
    return sorted(result, key=lambda e: (e['revision'], e['observed_at'], e['event_id']))
