"""Resolve trusted repository and workflow choices for a new development Run."""
import re

from .multica_intake import BINDING_FIELDS, _ISSUE_IDENTIFIER, _settings as _multica_settings, resolve_issue
from .workspace import (EVOLIS, EVOLIS_REPO, GENERIC, WORKFLOWS, WorkspaceError, repository_registry,
                        select_repository, workflow_for)

_INPUT = re.compile(r'(?:(?:开始工作|完成|处理|修复)\s*[:：]?\s*|'
                    r'(?i:implement|complete|start work(?: on)?)(?:\s*[:：]\s*|\s+))?'
                    rf'((?i:https://[^\s<>]+/issues/[^\s<>/?#]+)|{_ISSUE_IDENTIFIER.pattern})')


def issue_input(text):
    match = _INPUT.fullmatch(text.strip()) if isinstance(text, str) else None
    return match[1] if match else None


def configured_origin(root, repository=None):
    """Return the source checkout and verified origin slug for legacy callers."""
    slug, (repo, _), _ = select_repository(root, repository_registry(root), repository)
    return repo, slug


def _issue_repository(root, link, repository, *, registered):
    identity = ({'issue_id': link} if isinstance(link, str) and _ISSUE_IDENTIFIER.fullmatch(link)
                else {'issue_url': link})
    issue = resolve_issue(root, identity)
    if 'connection' in issue:
        configured = issue.get('repository')
        if (not registered and configured is not None and repository is not None
                and configured.casefold() != repository.casefold()):
            raise WorkspaceError('Overriding the Multica workspace repository requires a registered repository.')
        # Named integration defaults are convenience only. The explicit selection was already verified.
        return repository or configured, issue
    # Existing operator-authored scopes remain authoritative; never route from issue content.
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
    entries = repository_registry(root)
    issue = None
    selected = select_repository(root, entries, repository) if repository is not None else None
    if issue_url is not None:
        repository, issue = _issue_repository(root, issue_url, repository, registered=entries is not None)
    slug, selection, default = selected if selected is not None else select_repository(root, entries, repository)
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
