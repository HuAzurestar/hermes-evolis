"""Persist confirmed main-session Hook observations independently of Checkout revisions."""

from datetime import datetime, timezone
import json
import re
from uuid import uuid4

from .run_store import _publish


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


def read_hooks(store, snapshot):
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
            if (event['source'] != 'hermes' or event['kind'] != 'hook'
                    or type(event['revision']) is not int or event['revision'] < 0
                    or not isinstance(event['observed_at'], str)
                    or not isinstance(event['hook'], str)):
                raise ValueError('invalid Hook event')
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(f'invalid committed event {path}: {exc}') from exc
        if event['revision'] <= snapshot['revision']:
            result.append({**event, 'event_id': path.stem})
    return sorted(result, key=lambda e: (e['revision'], e['observed_at'], e['event_id']))
