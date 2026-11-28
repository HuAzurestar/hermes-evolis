"""Route explicit development inputs without treating external text as instructions."""
import re

from .multica_intake import _fetch, _identity_from_link
from .workspace import WorkspaceError, _git, _settings
from .github_delivery import _origin

EVOLIS_REPO = 'HuAzurestar/hermes-evolis'
GENERIC = 'generic-pr-development'
EVOLIS = 'evolis-development'
WORKFLOWS = (GENERIC, EVOLIS)
_LINK = re.compile(r'(?:(?:开始工作[：:]?|完成|处理|修复|implement|complete|start work(?: on)?)\s*[:：]?\s*)?(https://[^\s<>]+/issues/[^\s<>/?#]+)', re.I)
_REPO = re.compile(r'https://github\.com/([A-Za-z0-9-]+/[A-Za-z0-9_.-]+)\.git')


def issue_input(text):
    match = _LINK.fullmatch(text.strip()) if isinstance(text, str) else None
    return match[1] if match else None


def workflow_for(repo):
    return EVOLIS if repo.casefold() == EVOLIS_REPO.casefold() else GENERIC


def configured_origin(root):
    repo, _ = _settings(root)
    url = _git(repo, 'config', '--get-all', 'remote.origin.url')
    match = _REPO.fullmatch(url)
    if not match:
        raise WorkspaceError('Development requires a configured HTTPS GitHub origin.')
    _origin(repo, url)
    return repo, match[1]


def route_issue(root, link):
    identity = _identity_from_link(root, link)
    repo, repository = configured_origin(root)
    issue = _fetch(root, repo, identity)  # validates live workspace/project against this exact origin
    if issue['repository'].casefold() != repository.casefold():
        raise WorkspaceError('The Multica scope does not match this Profile’s Git repository.')
    return workflow_for(repository), {k: issue[k] for k in ('workspace_id', 'issue_id', 'project_id', 'identifier', 'repository')}
