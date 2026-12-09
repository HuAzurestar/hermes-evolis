"""Materialized parent-first trajectory tree, maintained in the index transaction."""

import json
import re
import sqlite3
from datetime import datetime, timezone
from hashlib import sha256
from typing import NamedTuple, cast

__all__ = ['TreeEntry', 'create_tree_index', 'index_tree_event', 'tree_page', 'turn_group_id']

_EVENT_ID = re.compile(r'[a-f0-9]{32}')
_UNCORRELATED = frozenset(('', 'unknown', '[REDACTED]'))
_NODE = '''
    INSERT INTO tree_nodes (run_id, node_id, parent_id, observed_at, event_id)
    VALUES (?, ?, ?, ?, ?)
'''
_ROOT = _NODE + '''
    ON CONFLICT (run_id, node_id) DO UPDATE SET observed_at = excluded.observed_at, event_id = excluded.event_id
    WHERE (excluded.observed_at, excluded.event_id) < (tree_nodes.observed_at, tree_nodes.event_id)
'''
_PAGE = '''
    SELECT n.node_id, n.parent_id, n.observed_at, e.task, e.kind, n.event_id
    FROM tree_nodes AS n JOIN events AS e ON e.event_id = n.event_id
    WHERE n.run_id = ? AND n.parent_id = ? AND (n.observed_at, n.node_id) > (?, ?)
    ORDER BY n.observed_at, n.node_id LIMIT ?
'''


class TreeEntry(NamedTuple):
    node_id: str
    parent_id: str
    observed_at: str
    task: str | None
    kind: str
    event_id: str


def create_tree_index(db: sqlite3.Connection) -> None:
    db.execute('DROP TABLE IF EXISTS tree_nodes')
    db.execute('''CREATE TABLE tree_nodes (
        run_id TEXT NOT NULL, node_id TEXT NOT NULL, parent_id TEXT NOT NULL,
        observed_at TEXT NOT NULL, event_id TEXT NOT NULL, PRIMARY KEY (run_id, node_id)
    ) WITHOUT ROWID''')
    db.execute('CREATE INDEX tree_page_order ON tree_nodes (run_id, parent_id, observed_at, node_id)')


def turn_group_id(run_id: str, session: object, turn: object, task: object) -> str:
    if not (isinstance(session, str) and isinstance(turn, str) and {session, turn}.isdisjoint(_UNCORRELATED)):
        return ''
    # The recorded task dimension determines identity. Current Run tasks determine labels only.
    base_task = task.rsplit('@', 1)[0] if isinstance(task, str) else None
    raw = json.dumps([run_id, base_task, session, turn]).encode()
    return 'turn-' + sha256(raw).hexdigest()


def _tree_time(observed_at: object) -> str | None:
    if not isinstance(observed_at, str):
        return None
    try:
        moment = datetime.fromisoformat(observed_at.removesuffix('Z') + '+00:00' if observed_at.endswith('Z')
                                        else observed_at)
        if moment.utcoffset() is not None:
            return moment.astimezone(timezone.utc).isoformat(timespec='microseconds')
    except (ValueError, OverflowError):
        pass
    return None


def index_tree_event(db: sqlite3.Connection, event: dict[str, object]) -> None:
    run_id, event_id, track = event.get('run_id'), event.get('event_id'), event.get('track')
    if not (isinstance(run_id, str) and isinstance(event_id, str) and _EVENT_ID.fullmatch(event_id)
            and track in ('agent', 'evolis')):
        return
    if (observed_at := _tree_time(event.get('observed_at'))) is None:
        return
    parent = turn_group_id(run_id, event.get('session_id'), event.get('turn_id'), event.get('task'))
    db.execute(_NODE, (run_id, event_id, parent, observed_at, event_id))
    if parent:
        # A delayed append can move a root earlier; children's seek order stays independent of append order.
        db.execute(_ROOT, (run_id, parent, '', observed_at, event_id))


def _anchor(db: sqlite3.Connection, run_id: str, cursor: str) -> tuple[str, str]:
    row = db.execute('SELECT parent_id, observed_at FROM tree_nodes WHERE run_id = ? AND node_id = ?',
                     (run_id, cursor)).fetchone()
    if row is None:
        raise ValueError('Cursor no longer identifies an item')
    return cast(tuple[str, str], row)


def _ordered(db: sqlite3.Connection, run_id: str, parent: str, after: tuple[str, str], limit: int) -> list[TreeEntry]:
    return [TreeEntry(*row) for row in db.execute(_PAGE, (run_id, parent, *after, limit))]


def _remaining(db: sqlite3.Connection, run_id: str, cursor: str, limit: int) -> tuple[tuple[str, str], list[TreeEntry]]:
    parent, at = _anchor(db, run_id, cursor)
    if parent:
        _, root_time = _anchor(db, run_id, parent)
        return (root_time, parent), _ordered(db, run_id, parent, (at, cursor), limit)
    return (at, cursor), _ordered(db, run_id, cursor, ('', ''), limit)


def tree_page(db: sqlite3.Connection, run_id: str, cursor: str | None, limit: int) -> list[TreeEntry]:
    """Seek to the exact node, then read at most a page of roots and children."""
    root_anchor, nodes = (('', ''), []) if cursor is None else _remaining(db, run_id, cursor, limit)
    if len(nodes) == limit:
        return nodes
    for root in _ordered(db, run_id, '', root_anchor, limit - len(nodes)):
        nodes.append(root)
        if len(nodes) < limit and root.node_id != root.event_id:
            nodes.extend(_ordered(db, run_id, root.node_id, ('', ''), limit - len(nodes)))
        if len(nodes) == limit:
            break
    return nodes
