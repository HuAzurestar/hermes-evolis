"""Resolve trusted repository and workflow choices for a new development Run."""
import re

from .multica_integration import _UUID
from .multica_intake import BINDING_FIELDS, _ISSUE_IDENTIFIER, _issue_ref, _settings as _multica_settings, resolve_issue
from .workspace import (EVOLIS, EVOLIS_REPO, GENERIC, WORKFLOWS, WorkspaceError, repository_registry,
                        select_repository, workflow_for)

_REF = re.compile(rf'(?<![\w./@%#-])(?:{_UUID.pattern}|{_ISSUE_IDENTIFIER.pattern})'
                  r'(?![\w/@%#-]|\.[\w.])', re.ASCII)
_URL = re.compile(r'(?:\[[^\[\]\n]*\]\()?([a-z][a-z0-9+.-]*://[^\s<>"“”‘’。！？、，；：）】》]+)', re.I | re.ASCII)
_ISSUE_PATH = re.compile(rf'/issues/(?:{_UUID.pattern}|{_ISSUE_IDENTIFIER.pattern})$')
_QUOTED = re.compile(r'```[\s\S]*?(?:```|\Z)|`[^`\n]*(?:`|$)|^\s*>[^\n]*', re.M)
_REPO = re.compile(r'(?<![\w./@%#-])([a-z0-9_.-]+/[a-z0-9_.-]+)(?![\w./@%#-])', re.I | re.ASCII)
_RELEASE = re.compile(r'(?<!\S)release_branch=(release-\d{14}-[a-f0-9]{3})(?!\S)')


def issue_entities(text):
    """Extract whole refs and repo slugs, never short IDs from inside a URL."""
    if not isinstance(text, str) or len(text) > 4096:
        return (), frozenset(), None
    text = _QUOTED.sub(' ', text)
    links = []

    def take_url(match):
        raw = match[1]
        # A closed Markdown link or sentence punctuation is not part of the URL.
        candidate = raw.rstrip(').,;!')
        if candidate.startswith('https://') and _ISSUE_PATH.search(candidate):
            links.append(candidate)
        return ' '

    plain = _URL.sub(take_url, text)
    refs = dict.fromkeys([*links, *(m[0] for m in _REF.finditer(plain))])
    repos = frozenset(m[1].rstrip('.').casefold() for m in _REPO.finditer(plain))
    releases = set(_RELEASE.findall(plain))
    return tuple(refs), repos, releases.pop() if len(releases) == 1 else None


class RepositoryChoice(WorkspaceError):
    def __init__(self, issue, options):
        self.issue, self.options = issue, tuple(sorted(options, key=str.casefold))
        super().__init__('The Multica issue maps to multiple repositories. Select one: ' + ', '.join(self.options) + '.')


def same_issue(left, right):
    return all(left.get(k) == right.get(k) for k in (
        'connection', 'connection_fingerprint', 'workspace_id', 'project_id', 'issue_id'))


def configured_origin(root, repository=None):
    """Return the source checkout and verified origin slug for legacy callers."""
    slug, (repo, _), _ = select_repository(root, repository_registry(root), repository)
    return repo, slug


def _issue_repository(root, link, repository, *, entries, expected_issue, include_title):
    identity = ({'issue_id': link} if _issue_ref(link)
                else {'issue_url': link})
    issue = resolve_issue(root, identity, include_title=include_title)
    if expected_issue is not None and not same_issue(issue, expected_issue):
        raise WorkspaceError('The confirmed Multica issue changed. Provide its full link again.')
    if 'connection' in issue:
        configured = issue.get('repository')
        if (entries is None and configured is not None and repository is not None
                and configured.casefold() != repository.casefold()):
            raise WorkspaceError('Overriding the Multica workspace repository requires a registered repository.')
        # Named integration defaults are convenience only. The explicit selection was already verified.
        if repository is None and configured is None and entries and len(entries) > 1:
            raise RepositoryChoice(issue, [row[0] for row in entries.values()])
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
        if entries is not None:
            options = [entries[key][0] for key in candidates if key in entries]
            if options:
                raise RepositoryChoice(issue, options)
        raise WorkspaceError('The Multica scope maps to multiple repositories. Select an explicit repository.')
    else:
        repository = candidates.pop()
    return repository, issue


def development_selection(root, *, workflow_name=None, issue_url=None, repository=None, expected_issue=None,
                          include_title=False):
    """Return (workflow id, GitHub slug, resolved path pair, optional issue binding)."""
    entries = repository_registry(root)
    issue = None
    selected = select_repository(root, entries, repository) if repository is not None else None
    if issue_url is not None:
        repository, issue = _issue_repository(root, issue_url, repository, entries=entries,
                                              expected_issue=expected_issue, include_title=include_title)
    slug, selection, default = selected if selected is not None else select_repository(root, entries, repository)
    workflow = workflow_name if workflow_name is not None else (default or workflow_for(slug))
    if workflow in WORKFLOWS and workflow != workflow_for(slug):
        raise WorkspaceError('The selected workflow does not match the configured repository.')
    if issue is not None:
        fields = (*BINDING_FIELDS, 'title') if include_title else BINDING_FIELDS
        issue = {k: issue[k] for k in fields if k in issue}
        issue['repository'] = slug
    return workflow, slug, selection, issue


def route_issue(root, link, repository=None):
    """Compatibility wrapper for callers that only need the workflow and issue."""
    workflow, _, _, issue = development_selection(root, issue_url=link, repository=repository)
    if issue is None:
        raise WorkspaceError('Provide an explicit Multica issue link or identifier.')
    return workflow, issue
