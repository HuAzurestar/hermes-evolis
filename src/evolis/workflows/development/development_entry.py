"""Resolve trusted repository and workflow choices for a new development Run."""
import re

from ...connectors.multica.multica_integration import _UUID
from ...connectors.multica.multica_intake import BINDING_FIELDS, _ISSUE_IDENTIFIER, _issue_ref, _settings as _multica_settings, resolve_issue
from ...core.config.project_context import load_projects, matched_projects, project_repository, project_route
from ...connectors.git.workspace import (EVOLIS, EVOLIS_REPO, GENERIC, WORKFLOWS, WorkspaceError, github_repository, local_repository,
                        repository_registry, select_repository, workflow_for)

LOCAL_WORKFLOW = 'local-git-workspace'

_MAX_INPUT_CHARS = 4096
_MAX_ISSUE_BODY_CHARS = 24000
_REF = re.compile(rf'(?<![\w./@%#-])(?:{_UUID.pattern}|{_ISSUE_IDENTIFIER.pattern})'
                  r'(?![\w/@%#-]|\.[\w.])', re.ASCII)
_URL = re.compile(r'(?:\[[^\[\]\n]*\]\()?([a-z][a-z0-9+.-]*://[^\s<>"“”‘’。！？、，；：）】》]+)', re.I | re.ASCII)
_ISSUE_PATH = re.compile(rf'/issues/(?:{_UUID.pattern}|{_ISSUE_IDENTIFIER.pattern})$')
_QUOTED = re.compile(r'```[\s\S]*?(?:```|\Z)|`[^`\n]*(?:`|$)|^\s*>[^\n]*', re.M)
_REPO = re.compile(r'(?<![\w./@%#-])([a-z0-9_.-]+/[a-z0-9_.-]+)(?![\w./@%#-])', re.I | re.ASCII)
_ALIAS = re.compile(r'(?<![\w./@%#-])(?:repo(?:sitory)?|仓库)[=:：]\s*([a-z0-9][a-z0-9_-]{0,63})'
                    r'(?![\w/@%#-]|\.[\w.])', re.I | re.ASCII)
_RELEASE = re.compile(r'(?<!\S)release_branch=(release-\d{14}-[a-f0-9]{3})(?!\S)')
_BODY_REPO = re.compile(
    r'(?<![\w./@%#:\\-])(?:https://github\.com/)?([a-z0-9_.-]+/[a-z0-9_.-]+?)'
    r'(?=$|[^\w./@%#:\\-]|\.(?=$|[\s)\]}]))', re.I | re.ASCII)


def issue_entities(text):
    """Extract whole refs and repo slugs, never short IDs from inside a URL."""
    if not isinstance(text, str) or len(text) > _MAX_INPUT_CHARS:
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
    repos = frozenset(m[1].rstrip('.').casefold() for pattern in (_REPO, _ALIAS) for m in pattern.finditer(plain))
    releases = set(_RELEASE.findall(plain))
    return tuple(refs), repos, releases.pop() if len(releases) == 1 else None


class RepositoryChoice(WorkspaceError):
    def __init__(self, issue, options):
        self.issue = {key: issue[key] for key in (
            'connection', 'connection_fingerprint', 'workspace_id', 'project_id', 'routing_project_id',
            'issue_id', 'identifier') if key in issue}
        self.options = tuple(sorted(options, key=str.casefold))
        super().__init__('The Multica issue maps to multiple repositories. Select one: ' + ', '.join(self.options) + '.')


def same_issue(left, right):
    return all(left.get(k) == right.get(k) for k in (
        'connection', 'connection_fingerprint', 'workspace_id', 'project_id', 'issue_id'))


def configured_origin(root, repository=None):
    """Return the source checkout and verified origin slug for legacy callers."""
    slug, (repo, _), _ = select_repository(root, repository_registry(root), repository)
    return repo, slug


def _project_options(projects, project, entries):
    options = {slug.casefold(): slug for slug in projects[1][project]['repositories'].values()
               if github_repository(slug)}
    if not options:
        raise WorkspaceError('The mapped Multica project has no GitHub delivery repository.')
    if entries is None or not options.keys() <= entries.keys():
        raise WorkspaceError('A mapped project references an unregistered repository.')
    return options


def _project_selection(projects, project, repository, options):
    selected = project_repository(projects, project, repository)
    if local_repository(selected):
        raise WorkspaceError('Use a standalone local Git workflow for a local-only repository.')
    return selected or (next(iter(options.values())) if len(options) == 1 else None)


def _body_repositories(issue, entries):
    # The provider supplied description is data, not a repository or URL to fetch.
    body = issue.get('routing_description')
    if not isinstance(body, str) or len(body) > _MAX_ISSUE_BODY_CHARS:
        return set()
    matches = set()
    for match in _BODY_REPO.finditer(body):
        slug = match[1].casefold()
        if match[0].lower().startswith('https://') and slug.endswith('.git'):
            slug = slug[:-4]
        if slug in entries:
            matches.add(slug)
    return matches


def _named_selection(issue, repository, entries, projects):
    # Exact connection/workspace/project routes remain scoped. Inheriting a
    # project for routing must not change the canonical child issue binding.
    project_id = issue.get('routing_project_id', issue['project_id'])
    project = project_route(projects, {**issue, 'project_id': project_id})
    options = _project_options(projects, project, entries) if project is not None else None
    configured = issue.get('repository')
    if repository is not None:
        if project is not None:
            return _project_selection(projects, project, repository, options), 'explicit', project
        if entries is None and configured is not None and configured.casefold() != repository.casefold():
            raise WorkspaceError('Overriding the Multica workspace repository requires a registered repository.')
        return repository, 'explicit', None

    pool = options if options is not None else (entries or {})
    native = {slug.casefold() for slug in issue.get('project_repos', ()) if github_repository(slug)} & pool.keys()
    if len(native) == 1:
        return next(iter(native)), 'multica_project_resource', project
    if project is not None and options is not None:
        if selected := _project_selection(projects, project, None, options):
            return selected, 'multica_project_mapping', project
        raise RepositoryChoice(issue, options.values())

    matches = matched_projects(projects, issue)
    if matches:
        if len(matches) == 1:
            match = next(iter(matches))
            options = _project_options(projects, match, entries)
            if selected := _project_selection(projects, match, None, options):
                return selected, 'project_rule', match
        else:
            options = {key: slug for match in matches
                       for key, slug in _project_options(projects, match, entries).items()}
            if len(options) == 1:
                return next(iter(options.values())), 'project_rule', None
        raise RepositoryChoice(issue, options.values())

    if len(native) > 1 and entries is not None:
        raise RepositoryChoice(issue, (entries[key][0] for key in native))
    if default := projects[0].get('default_project'):
        options = _project_options(projects, default, entries)
        if selected := _project_selection(projects, default, None, options):
            return selected, 'default_project', default
        raise RepositoryChoice(issue, options.values())
    if configured is not None:
        return configured, 'multica_default', None
    if entries and len(entries) == 1:
        return next(iter(entries)), 'single_registered_repository', None
    if entries:
        mentions = _body_repositories(issue, entries)
        if len(mentions) == 1:
            return next(iter(mentions)), 'issue_body_allowlist', None
        raise RepositoryChoice(issue, (row[0] for row in entries.values()))
    return None, 'legacy_workspace', None


def _issue_repository(root, link, repository, *, entries, expected_issue, include_title, projects):
    identity = ({'issue_id': link} if _issue_ref(link)
                else {'issue_url': link})
    issue = resolve_issue(root, identity, include_title=include_title, include_routing=True,
                          include_project_resources=repository is None)
    if expected_issue is not None and (not same_issue(issue, expected_issue)
            or 'routing_project_id' in expected_issue
            and expected_issue['routing_project_id'] != issue.get('routing_project_id')):
        raise WorkspaceError('The confirmed Multica issue changed. Provide its full link again.')
    if 'connection' in issue:
        slug, source, project = _named_selection(issue, repository, entries, projects)
        return slug, issue, source, project
    # Existing operator-authored scopes remain authoritative; never route from issue content.
    explicit = repository is not None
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
    return repository, issue, 'explicit' if explicit else 'legacy_multica_scope', None


def development_selection(root, *, workflow_name=None, issue_url=None, repository=None, expected_issue=None,
                          include_title=False, projects=None, routing=None):
    """Return workflow, GitHub slug, paths and binding; optionally report the routing decision."""
    if local_repository(repository) or workflow_name == LOCAL_WORKFLOW:
        if issue_url is not None or not local_repository(repository) or workflow_name not in (None, LOCAL_WORKFLOW):
            raise WorkspaceError('Local Git requires an explicit local repository and a standalone local workflow.')
        slug, selection, _ = select_repository(root, repository_registry(root, include_local=True), repository,
                                              allow_local=True)
        return LOCAL_WORKFLOW, slug, selection, None
    entries = repository_registry(root)
    issue = None
    selected = None
    source = project = None
    if issue_url is not None:
        projects = load_projects(root) if projects is None else projects
        if repository is not None and (github_repository(repository) or not projects[1]):
            selected = select_repository(root, entries, repository)
        repository, issue, source, project = _issue_repository(
            root, issue_url, repository, entries=entries, expected_issue=expected_issue,
            projects=projects, include_title=include_title)
    slug, selection, default = selected or select_repository(root, entries, repository)
    workflow = workflow_name if workflow_name is not None else (default or workflow_for(slug))
    if workflow in WORKFLOWS and workflow != workflow_for(slug):
        raise WorkspaceError('The selected workflow does not match the configured repository.')
    if issue is not None:
        fields = (*BINDING_FIELDS, 'title') if include_title else BINDING_FIELDS
        issue = {k: issue[k] for k in fields if k in issue}
        issue['repository'] = slug
        if routing is not None:
            routing.update(repository=slug, source=source, **({'project': project} if project else {}))
    return workflow, slug, selection, issue


def route_issue(root, link, repository=None):
    """Compatibility wrapper for callers that only need the workflow and issue."""
    workflow, _, _, issue = development_selection(root, issue_url=link, repository=repository)
    if issue is None:
        raise WorkspaceError('Provide an explicit Multica issue link or identifier.')
    return workflow, issue
