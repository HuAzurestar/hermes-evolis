"""Resolve trusted repository and workflow choices for a new development Run."""
import json
from pathlib import Path
import re

from .github_delivery import _origin
from .multica_intake import BINDING_FIELDS, _ISSUE_IDENTIFIER, _settings as _multica_settings, resolve_issue
from .workspace import WorkspaceError, _identity, _settings, github_origin, github_repository

EVOLIS_REPO = 'HuAzurestar/hermes-evolis'
GENERIC = 'generic-pr-development'
EVOLIS = 'evolis-development'
WORKFLOWS = (GENERIC, EVOLIS)
_INPUT = re.compile(r'(?:(?:开始工作|完成|处理|修复)\s*[:：]?\s*|'
                    r'(?i:implement|complete|start work(?: on)?)(?:\s*[:：]\s*|\s+))?'
                    rf'((?i:https://[^\s<>]+/issues/[^\s<>/?#]+)|{_ISSUE_IDENTIFIER.pattern})')
_WORKFLOW = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,79}')


def issue_input(text):
    match = _INPUT.fullmatch(text.strip()) if isinstance(text, str) else None
    return match[1] if match else None


def workflow_for(repo):
    return EVOLIS if repo.casefold() == EVOLIS_REPO.casefold() else GENERIC


def _unique_keys(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError('Duplicate repository registry key.')
    return result


def _registry(root):
    path = root / 'evolis' / 'repositories.json'
    try:
        raw = path.read_text(encoding='utf-8-sig')
    except FileNotFoundError as exc:
        if not path.is_symlink():
            return None  # Only a missing registry enables the paired .env fallback.
        raise WorkspaceError('Invalid Profile evolis/repositories.json.') from exc
    except (OSError, ValueError) as exc:
        raise WorkspaceError('Invalid Profile evolis/repositories.json.') from exc
    try:
        config = json.loads(raw, object_pairs_hook=_unique_keys)
        rows = config['repositories'] if isinstance(config, dict) and config.keys() == {'repositories'} else None
        if not isinstance(rows, list) or not rows:
            raise ValueError('The repository registry must contain at least one entry.')
        result = {}
        for row in rows:
            fields = {'repository', 'repo_dir', 'workspace_root'}
            if (not isinstance(row, dict) or not fields <= row.keys()
                    or row.keys() - (fields | {'default_workflow'}) or not github_repository(row['repository'])):
                raise ValueError('Invalid repository registry entry.')
            slug = row['repository']
            key = slug.casefold()
            if key in result:
                raise WorkspaceError('Duplicate repository slug in Profile evolis/repositories.json.')
            default = row.get('default_workflow')
            if ('default_workflow' in row and (not isinstance(default, str) or not _WORKFLOW.fullmatch(default)
                                               or default in WORKFLOWS and default != workflow_for(slug))):
                raise ValueError('Invalid default workflow for the repository.')
            paths = []
            for field in ('repo_dir', 'workspace_root'):
                value = row[field]
                if not isinstance(value, str) or not value.strip() or '\0' in value:
                    raise ValueError('Invalid repository registry path.')
                paths.append((root / Path(value).expanduser()).resolve())
            repo, workspaces = paths
            if workspaces.is_relative_to(repo):
                raise ValueError('The workspace root must be outside the source checkout.')
            result[key] = (slug, (repo, workspaces), default)
    except WorkspaceError:
        raise
    except (OSError, ValueError, RuntimeError, RecursionError) as exc:
        raise WorkspaceError('Invalid Profile evolis/repositories.json.') from exc
    return result


def _selected(root, entries, repository):
    if repository is not None and not github_repository(repository):
        raise WorkspaceError('Select a GitHub repository as owner/name.')
    if entries is None:
        selection = _settings(root)
        default = None
    else:
        if repository is None:
            if len(entries) != 1:
                slugs = ', '.join(row[0] for _, row in sorted(entries.items()))
                raise WorkspaceError(f'Multiple Git repositories are configured. Select an explicit repository: {slugs}.')
            repository = next(iter(entries))
        entry = entries.get(repository.casefold())
        if entry is None:
            raise WorkspaceError('The selected repository is not registered in this Profile.')
        _, selection, default = entry
    repo, workspaces = selection
    if workspaces.is_relative_to(repo):
        raise WorkspaceError('The workspace root must be outside the source checkout.')
    _identity(repo)
    url, actual = github_origin(repo)
    if repository is not None and actual.casefold() != repository.casefold():
        raise WorkspaceError('The selected repository does not match the local Git origin.')
    _origin(repo, url)
    return actual, selection, default


def configured_origin(root, repository=None):
    """Return the source checkout and verified origin slug for legacy callers."""
    slug, (repo, _), _ = _selected(root, _registry(root), repository)
    return repo, slug


def _issue_repository(root, link, repository):
    identity = ({'issue_id': link} if isinstance(link, str) and _ISSUE_IDENTIFIER.fullmatch(link)
                else {'issue_url': link})
    issue = resolve_issue(root, identity)
    if 'connection' in issue:
        configured = issue.get('repository')
        if configured is not None and repository is not None and configured.casefold() != repository.casefold():
            raise WorkspaceError('The selected repository does not match the configured Multica workspace repository.')
        # With no mapping, normal repository selection permits the single trusted
        # repository and requires an explicit choice only when several are registered.
        return repository or configured, issue
    # Existing operator-authored scopes remain valid; never route from issue content.
    scopes, _ = _multica_settings(root)
    candidates = {slug.casefold() for scope in scopes if scope['workspace_id'] == issue['workspace_id']
                  and scope['project_id'] == issue['project_id'] and (slug := scope.get('repository'))}
    if repository is not None:
        if repository.casefold() not in candidates:
            raise WorkspaceError('The selected repository does not match the authorized Multica issue scope.')
    elif not candidates:
        raise WorkspaceError('No repository is configured for the Multica issue workspace and project.')
    elif len(candidates) != 1:
        raise WorkspaceError('The Multica scope maps to multiple repositories. Select an explicit repository.')
    else:
        repository = candidates.pop()
    return repository, issue


def development_selection(root, *, workflow_name=None, issue_url=None, repository=None):
    """Return (workflow id, GitHub slug, resolved path pair, optional issue binding)."""
    entries = _registry(root)
    issue = None
    selected = _selected(root, entries, repository) if repository is not None else None
    if issue_url is not None:
        repository, issue = _issue_repository(root, issue_url, repository)
    slug, selection, default = selected if selected is not None else _selected(root, entries, repository)
    workflow = workflow_name if workflow_name is not None else (default or workflow_for(slug))
    if workflow in WORKFLOWS and workflow != workflow_for(slug):
        raise WorkspaceError('The selected workflow does not match the configured repository.')
    if issue is not None:
        issue = {k: issue[k] for k in BINDING_FIELDS if k in issue}
        issue['repository'] = slug
    return workflow, slug, selection, issue


def route_issue(root, link, repository=None):
    """Compatibility wrapper for callers that only need the workflow and issue."""
    workflow, _, _, issue = development_selection(root, issue_url=link, repository=repository)
    if issue is None:
        raise WorkspaceError('Provide an explicit Multica issue link or identifier.')
    return workflow, issue
