"""Bounded discovery pages. Provider reads are single pages, not global text searches."""

import json
import re
from datetime import datetime, timezone
from functools import lru_cache
from hashlib import sha256
from pathlib import Path

from evolis.contracts.train_picker import Page, Pick, Query

from .github import GitHubRead
from .train_sources import inspect_run

__all__ = ['github_page', 'identity', 'offset', 'page', 'run_page']

_RESOURCES = {'github_issue': 'issues', 'github_pr': 'pulls', 'git_tag': 'tags'}


def identity(*parts) -> str:
    return sha256(json.dumps(parts, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _token(query: Query, fence: str, index: int) -> str:
    return f"{index}:{identity(query.model_dump(exclude={'cursor'}), fence, index)}"


def offset(query: Query, fence: str) -> int:
    if not query.cursor:
        return 0
    index = query.cursor.partition(':')[0]
    if not re.fullmatch('[1-9][0-9]{0,8}', index) or _token(query, fence, int(index)) != query.cursor:
        raise ValueError('invalid_source_cursor')
    return int(index)


def _matches(query: Query, item: Pick) -> bool:
    return any(query.keyword.strip().casefold() in field.casefold()
               for field in (item.native_id, item.title, item.number, item.scope))


def page(query: Query, fence: str, items: list[Pick], following: int | None) -> Page:
    if len({item.key for item in items}) != len(items) or len(items) > query.limit:
        raise ValueError('invalid_source_page')
    return Page(items=[item for item in items if _matches(query, item)],
                next_cursor=_token(query, fence, following) if following else None,
                search_scope='profile' if query.kind == 'run' else 'current_page',
                association_only=query.kind in ('github_pr', 'git_tag'))


def _github_item(query: Query, row: dict) -> Pick:
    if query.kind == 'git_tag':
        number = native = title = row['name']
        pin = row['commit']['sha']
        if not re.fullmatch('[0-9a-f]{40}', pin):
            raise ValueError('invalid_tag_pin')
    else:
        if any(type(row[k]) is not int or row[k] <= 0 for k in ('number', 'id')):
            raise ValueError('invalid_github_issue')
        native, number, title = str(row['id']), f"#{row['number']}", row['title']
        pin = row.get('updated_at')
    scope = query.repository or ''
    key = identity(query.kind, scope.casefold(), native)
    return Pick(kind=query.kind, native_id=native, scope=scope, number=number, title=title, key=key,
                version=identity(key, number, title, pin), can_declare=query.kind == 'github_issue')


def github_page(root: Path, query: Query) -> Page:
    fence = identity(str(root.resolve()), query.repository)
    index = offset(query, fence)
    reader = GitHubRead(ValueError)
    raw, more = reader.train_page(query.repository or '', _RESOURCES[query.kind], index + 1, query.limit)
    rows = json.loads(raw)
    if not isinstance(rows, list) or len(rows) > query.limit or not all(isinstance(row, dict) for row in rows):
        raise ValueError('invalid_source_page')
    items = [_github_item(query, row) for row in rows if query.kind != 'github_issue' or 'pull_request' not in row]
    return page(query, fence, items, index + 1 if more else None)


@lru_cache(maxsize=4096)
def _indexed(root: Path, key: str, stamp: tuple[int, ...]) -> tuple[float, Pick]:
    """Cache display data only. Binding still reads and verifies the committed Run."""
    data, hot = inspect_run(root, key)
    try:
        updated = datetime.fromisoformat(data['timestamp'].replace('Z', '+00:00'))
        timestamp = (updated if updated.tzinfo else updated.replace(tzinfo=timezone.utc)).timestamp()
    except (AttributeError, ValueError, OverflowError, OSError):
        timestamp = stamp[0] / 1e9
    scope = hot.repository if hot else (data['repository'] or 'profile')
    item = Pick(kind='run', scope=scope, native_id=key, key=identity('run', str(root), key),
                number=hot.identifier if hot and hot.identifier else data['number'], title=data['title'],
                version=data['version'], project_id=hot.project_id if hot else data['project_id'], can_bind=bool(hot))
    return timestamp, item


def _entries(directory: Path):
    for entry in directory.glob('*'):
        if not re.fullmatch('[a-f0-9]{32}', entry.name) or entry.is_symlink():
            continue
        try:
            stat = (entry / 'run.json').lstat()
            yield _indexed(directory.parent.parent, entry.name,
                           (stat.st_mtime_ns, stat.st_size, stat.st_ino, stat.st_ctime_ns))
        except (ValueError, KeyError, TypeError, AttributeError, FileNotFoundError, NotADirectoryError):
            continue


def run_page(root: Path, query: Query) -> Page:
    root = root.resolve()
    directory = root / 'evolis' / 'runs'
    if directory.resolve() != directory:
        raise ValueError('invalid_run_directory')
    rows = [(ts, item) for ts, item in _entries(directory)
            if (not query.hot_only or item.can_bind)
            and (not query.project_id or item.project_id == query.project_id)
            and (not query.repository or item.scope == query.repository)
            and (not query.keyword or _matches(query, item))]
    rows.sort(key=lambda pair: (-pair[0], pair[1].native_id))
    fence = identity(str(root), [(item.native_id, item.version) for _, item in rows])
    start = offset(query, fence)
    end = start + query.limit
    return page(query, fence, [item for _, item in rows[start:end]], end if end < len(rows) else None)
