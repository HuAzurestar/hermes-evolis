"""Verify Multica issue identities for Run intake and standalone reads."""

import json
from pathlib import Path
import re
from ...gateway.multica import Endpoint  # noqa: TID252 - relocatable Hermes payload

from .multica_integration import (
    MulticaReadFailure, _SLUG, _active, _bound_fingerprint, _cli_path, profile_command, _legacy_command, _load, _named,
    _policy_allows, _read_json, _repo, _rows, _url, _uuid, _workspaces, command_for_bound,
)
from .multica_tracker import ISSUE_IDENTIFIER as _ISSUE_IDENTIFIER
from .multica_tracker import MulticaTracker, read_issue_row as _issue
from ..git.workspace import WorkspaceError, _git

BIND = 'evolis_multica_issue_bind'
READ = 'evolis_multica_issue_read'
DETAILS = 'evolis_multica_issue_details'
TOOLS = frozenset((BIND, READ, DETAILS))
METHOD = 'evolis.multica_intake_receipt'
_PROFILE = re.compile(r'[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,127}')
BINDING_FIELDS = ('workspace_id', 'project_id', 'issue_id', 'identifier', 'repository',
                  'connection', 'connection_fingerprint', 'roles', 'issue_url')
BINDING_IDENTITY = ('workspace_id', 'project_id', 'issue_id', 'repository', 'connection', 'connection_fingerprint')
_ROUTING_TITLE_LIMIT = 1000
_ROUTING_DESCRIPTION_LIMIT = 24000


def _issue_ref(value):
    return _uuid(value) or (isinstance(value, str) and _ISSUE_IDENTIFIER.fullmatch(value) is not None)


def _config(root):
    # Operator-owned connection and scopes only; no active-issue singleton.
    try:
        cfg = json.loads((root / 'evolis' / 'multica.json').read_text(encoding='utf-8-sig'))
    except (OSError, ValueError) as exc:
        raise WorkspaceError('Missing or invalid Profile evolis/multica.json.') from exc
    if not isinstance(cfg, dict) or cfg.keys() - {'scopes', 'cli_path', 'cli_profile', 'server_url'}:
        raise WorkspaceError('Invalid Multica connection or scopes.')
    scopes = cfg.get('scopes')
    if not isinstance(scopes, list) or not scopes or any(
            not isinstance(s, dict) or not {'workspace_id', 'project_id'} <= s.keys()
            or s.keys() - {'workspace_id', 'project_id', 'repository', 'workspace_slug'}
            or not _uuid(s['workspace_id'])
            or (s['project_id'] is not None and not _uuid(s['project_id']))
            or ('repository' in s and not _repo(s['repository']))
            or ('workspace_slug' in s and (not isinstance(s['workspace_slug'], str)
                or not _SLUG.fullmatch(s['workspace_slug']))) for s in scopes):
        raise WorkspaceError('Invalid Multica scopes.')
    return cfg


def _settings(root):
    cfg = _config(root)
    command = ['multica']
    if 'cli_path' in cfg:
        command = [_cli_path(cfg['cli_path'])]
    if 'cli_profile' in cfg:
        name = cfg['cli_profile']
        if not isinstance(name, str) or not _PROFILE.fullmatch(name) or name.endswith('.'):
            raise WorkspaceError('Invalid Multica cli_profile.')
        command += ['--profile', name]
    if 'server_url' in cfg:
        _url(cfg['server_url'])
        command += ['--server-url', cfg['server_url'].rstrip('/')]
    return cfg['scopes'], [Endpoint(command[0], root), *command[1:]]


def _identity_from_link(root, link):
    cfg = _config(root)
    if 'server_url' not in cfg:
        raise WorkspaceError('This Profile has no trusted Multica server URL; use a confirmed workspace_id and issue_id.')
    configured, target = _url(cfg['server_url']), _url(link)
    if not _same_origin(configured, target):
        raise WorkspaceError('The Multica link is outside the configured server.')
    route = _route(configured, target)
    if not route:
        raise WorkspaceError('Expected a full Multica issue link with a workspace for the configured server.')
    if not _issue_ref(route[2]):
        raise WorkspaceError('Expected a Multica issue UUID or issue identifier such as TEST-4 in the link.')
    matches = {s['workspace_id'] for s in cfg['scopes'] if s.get('workspace_slug') == route[1]}
    if len(matches) != 1:
        raise WorkspaceError(f'Multica workspace slug {route[1]} is not uniquely authorized by this Profile; no issue was queried.')
    return {'workspace_id': matches.pop(), 'issue_id': route[2]}


def _same_origin(configured, target):
    return (target.hostname, target.port or 443) == (configured.hostname, configured.port or 443)


def _route(configured, target):
    match = re.fullmatch(re.escape(configured.path.rstrip('/')) + r'/([^/]+)/issues/([^/]+)', target.path)
    return match if match and _SLUG.fullmatch(match[1]) else None


def _git_scopes(cwd, scopes):
    if cwd is None:  # A read-only Run need not create a Git worktree.
        return scopes
    origins = [_git(cwd, *command).splitlines() for command in (
        ('config', '--get-all', 'remote.origin.url'), ('remote', 'get-url', '--all', 'origin'))]
    if any(len(values) != 1 for values in origins):
        raise WorkspaceError('Bound Git origin does not match an authorized repository.')

    def matches(repository):
        expected = {f'{prefix}{repository}{suffix}'.casefold()
                    for prefix in ('https://github.com/', 'git@github.com:', 'ssh://git@github.com/')
                    for suffix in ('', '.git')}
        return all(urls[0].casefold() in expected for urls in origins)

    eligible = [scope for scope in scopes if scope.get('repository') and matches(scope['repository'])]
    if not eligible:
        raise WorkspaceError('Bound Git origin does not match an authorized repository.')
    return eligible


def binding(snapshot):
    # The first accepted bind is immutable and lives alongside the successful
    # Task call in one committed Run revision, not in an editable singleton.
    for decision in snapshot['decisions']:
        if (decision.get('kind') == 'task_tool_finished' and decision.get('tool_name') == BIND
                and decision.get('status') == 'ok' and not decision.get('late_after_stop')
                and not decision.get('late_after_takeover') and 'multica_binding' in decision):
            return decision['multica_binding']
    return None


def _fetch(root, cwd, identity, bound=None, *, details=False, include_title=False):
    scopes, command = _settings(root)
    if 'workspace_id' not in identity:
        # Project scopes may repeat a workspace. Never fall back to the CLI's
        # default workspace or probe a list of possible destinations.
        workspaces = {s['workspace_id'] for s in scopes}
        if len(workspaces) != 1:
            raise WorkspaceError(
                'Multiple Multica workspaces are configured; issue_id alone cannot identify the target. '
                'Ask the user to choose the target workspace or provide the full issue link. '
                'Then retry with the confirmed workspace_id. No workspace was queried or bound. '
                f'Configured workspace IDs: {", ".join(sorted(workspaces))}.')
        identity = {**identity, 'workspace_id': next(iter(workspaces))}
    scopes = [s for s in scopes if s['workspace_id'] == identity['workspace_id']]
    if bound is not None:
        scopes = [s for s in scopes if s['project_id'] == bound['project_id'] and (
            (cwd is None and 'repository' not in bound)
            or s.get('repository', '').casefold() == bound.get('repository', '').casefold())]
    if not scopes:
        raise WorkspaceError('The Multica workspace or bound project is outside the configured scope.')
    scopes = _git_scopes(cwd, scopes)
    # A migration must not broaden an old Task's project/repository scope.
    command, env = _legacy_command(root, identity['workspace_id'], command)
    row = _issue(command, env, identity['workspace_id'], identity['issue_id'])
    assert row is not None
    if bound is not None and row['id'] != bound['issue_id']:
        raise WorkspaceError('This Run is already bound to a different Multica issue.')
    scope = next((s for s in scopes if s['project_id'] == row['project_id']), None)
    if scope is None:
        raise WorkspaceError('The Multica issue project is outside the configured scope.')
    routing = {'repository': scope['repository']} if cwd is not None or (bound and 'repository' in bound) else {}
    return _result(row, details=details, include_title=include_title, **routing)


def search_issues(root, query):
    """Read candidate identities from authorized workspaces, never issue prose for routing."""
    if not isinstance(query, str) or not query.strip() or len(query) > 200 or any(ord(c) < 32 for c in query):
        raise WorkspaceError('Provide a short issue title or search phrase (up to 200 characters).')
    cfg = _load(root)
    targets = []
    if cfg is None:
        scopes, base = _settings(root)
        server = _config(root).get('server_url')
        if server is None:
            raise WorkspaceError('Configure a trusted Multica server URL to search issue candidates.')
        workspaces = {(s['workspace_id'], s['workspace_slug']) for s in scopes if 'workspace_slug' in s}
        for wid, slug in sorted(workspaces):
            command, env = _legacy_command(root, wid, base)
            targets.append((wid, slug, server, command, env, None, None,
                            {s['project_id'] for s in scopes if s['workspace_id'] == wid}))
    else:
        cfg = _active(cfg)
        name = cfg['default_connection']
        if name is None and len(cfg['connections']) == 1:
            name = next(iter(cfg['connections']))
        if name is None:
            raise WorkspaceError('Configure a default Multica connection or ask the user for the full issue link.')
        connection = _named(cfg, name)
        command, env = profile_command(root, connection, cfg)
        fingerprint = _bound_fingerprint(cfg, name)
        targets = [(w['id'], w['slug'], connection['server_url'], command, env, name, fingerprint, None)
                   for w in _workspaces(connection, command, env)]
    if not targets:
        raise WorkspaceError('No authorized Multica workspace with a known slug is available to search.')
    results = {}
    for wid, slug, server, command, env, name, fingerprint, projects in targets:
        data = _read_json([*command, '--workspace-id', wid, 'issue', 'search', '--limit', '4',
                           '--output', 'json', '--', query.strip()], env)
        rows = data.get('issues') if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise WorkspaceError('Multica did not return a list of issue candidates.')
        for row in rows[:4]:
            if (not isinstance(row, dict) or row.get('workspace_id') != wid or not _uuid(row.get('id'))
                    or not isinstance(row.get('identifier'), str) or not _ISSUE_IDENTIFIER.fullmatch(row['identifier'])
                    or 'project_id' not in row or row['project_id'] is not None and not _uuid(row['project_id'])):
                raise WorkspaceError('Multica returned an invalid issue candidate.')
            if projects is not None and row['project_id'] not in projects:
                continue
            link = f"{server.rstrip('/')}/{slug}/issues/{row['id']}"
            if link in results and results[link]['workspace_id'] != wid:
                raise WorkspaceError('Issue candidates are ambiguous; ask for a full Multica issue link.')
            results[link] = {'issue_url': link, 'workspace_id': wid, 'project_id': row['project_id'],
                             'issue_id': row['id'], 'identifier': row['identifier'],
                             'connection': name, 'connection_fingerprint': fingerprint,
                             'title': ' '.join(str(row.get('title', '')).split())[:160]}
    return list(results.values())[:4]


def _result(row, *, details, include_title=False, **routing):
    result = {'workspace_id': row['workspace_id'], 'issue_id': row['id'], 'project_id': row['project_id'],
              'identifier': row['identifier'], 'issue_status': row['status'], **routing}
    if include_title and isinstance(title := row.get('title'), str):
        result['title'] = title
    if details:
        if isinstance(row.get('description'), str) and len(row['description']) > 24000:
            raise WorkspaceError('Issue description exceeds the inline limit; consult the original issue.')
        result['issue_content'] = {key: value[:limit] for key, limit in (('title', 1000), ('description', 24000))
                                   if isinstance(value := row.get(key), str)}
    return result


def _inputs(args):
    if (not isinstance(args, dict) or not args.keys() <= {'issue_id', 'workspace_id', 'connection'}
            or not _issue_ref(args.get('issue_id'))
            or ('workspace_id' in args and not _uuid(args['workspace_id']))):
        raise WorkspaceError('Supply issue_url, or issue_id (UUID or issue identifier such as TEST-4) '
                             'with an optional workspace_id UUID.')
    return args


def resolve_issue(profile_root, identity, *, cwd=None, repository=None, bound=None, details=False,
                  include_title=False, include_routing=False, include_project_resources=True):
    """Resolve an authorized issue selector, optionally projecting named intake routing facts."""
    root = Path(profile_root)
    if not isinstance(identity, dict):
        raise WorkspaceError('Expected an explicit Multica issue selector.')
    if repository is not None and not _repo(repository):
        raise WorkspaceError('Invalid requested GitHub repository.')
    if bound is not None:
        args = _inputs(identity)
        if (args.get('connection', bound.get('connection')) != bound.get('connection')
                or args.get('workspace_id', bound['workspace_id']) != bound['workspace_id']
                or args['issue_id'] not in (bound['issue_id'], bound['identifier'])):
            raise WorkspaceError('This Run is already bound to a different Multica issue.')
        args = {'workspace_id': bound['workspace_id'], 'issue_id': args['issue_id']}
        if 'connection' not in bound and 'connection_fingerprint' not in bound:
            return _fetch(root, cwd, args, bound, details=details, include_title=include_title)
        command, env = command_for_bound(root, bound)
        row = _issue(command, env, args['workspace_id'], args['issue_id'])
        assert row is not None
        if (row['id'], row['project_id']) != (bound['issue_id'], bound['project_id']):
            raise WorkspaceError('Multica did not return the bound issue and project.')
        return _result(row, details=details, include_title=include_title, **{k: bound[k] for k in (
            'repository', 'connection', 'connection_fingerprint', 'roles', 'issue_url') if k in bound})

    cfg = _load(root)
    from_link = identity.keys() == {'issue_url'}
    if cfg is None:
        args = _identity_from_link(root, identity['issue_url']) if from_link else _inputs(identity)
        if 'connection' in args:
            raise WorkspaceError('The named Multica connection is not configured.')
        return _fetch(root, cwd, args, details=details, include_title=include_title)
    row, workspace, name, command, env = _configured_issue(root, _active(cfg), identity)
    connection, wid = cfg['connections'][name], workspace['id']
    if repository is None:
        defaults = connection.get('defaults', {}).get(wid, {})
        if 'project_id' not in defaults or defaults['project_id'] == row['project_id']:
            repository = defaults.get('repository')
    result = _result(row, details=details, include_title=include_title,
                     connection=name, connection_fingerprint=_bound_fingerprint(cfg, name),
                     issue_url=f"{connection['server_url']}/{workspace['slug']}/issues/{row['id']}",
                     roles=connection['roles'].get(wid, {}), **({'repository': repository} if repository else {}))
    if include_routing:
        result.update(_routing_facts(row, command, env, include_project_resources=include_project_resources))
    return result


def _routing_facts(row, command, env, *, include_project_resources=True):
    item = MulticaTracker(command, env, row['workspace_id']).project_verified_issue(
        row, include_project_resources=include_project_resources)
    description = row.get('description')
    # Clipped issue prose could hide a second repository mention.
    return {'routing_project_id': item.project_id,
            'project_repos': tuple(repo.repository for repo in item.project_repos),
            'routing_labels': item.labels,
            'routing_title': item.title if len(item.title) <= _ROUTING_TITLE_LIMIT else '',
            'routing_description': (description if isinstance(description, str)
                                    and len(description) <= _ROUTING_DESCRIPTION_LIMIT else '')}


def _configured_issue(root, cfg, identity, *, link_connection=None):
    """Verify issue identity using only the configured connection and workspace scope."""
    workspace_slug = None
    if identity.keys() == {'issue_url'}:
        link = _url(identity['issue_url'])
        candidates = []
        connections = (cfg['connections'].items() if link_connection is None
                       else [(link_connection, _named(cfg, link_connection))])
        for name, connection in connections:
            server = _url(connection['server_url'])
            if _same_origin(server, link) and (route := _route(server, link)):
                candidates.append((name, route[1], route[2]))
        if len(candidates) != 1:
            raise WorkspaceError('The Multica link does not match one uniquely configured server and instance path.')
        name, workspace_slug, issue_ref = candidates[0]
        args = _inputs({'issue_id': issue_ref})
    else:
        args = _inputs(identity)
        name = args.get('connection', cfg['default_connection'])
        if name is None and len(cfg['connections']) == 1:
            name = next(iter(cfg['connections']))
        if name is None:
            raise WorkspaceError('Select a configured Multica connection or give its full issue link.')
    connection = _named(cfg, name)
    if 'workspace_id' in args and not _policy_allows(connection, args['workspace_id']):
        raise WorkspaceError('The Multica workspace is outside the configured scope.')
    command, env = profile_command(root, connection, cfg)
    workspaces = _workspaces(connection, command, env)
    if workspace_slug is not None:
        workspaces = [w for w in workspaces if w['slug'] == workspace_slug]
    elif 'workspace_id' in args:
        workspaces = [w for w in workspaces if w['id'] == args['workspace_id']]
    if not workspaces or (workspace_slug is not None and len(workspaces) != 1):
        raise WorkspaceError('The Multica workspace is not uniquely accessible under this connection.')
    issue_ref = args['issue_id']
    if len(workspaces) == 1:
        row = _issue(command, env, workspaces[0]['id'], issue_ref)
    else:
        if _uuid(issue_ref):
            raise WorkspaceError('Give the workspace ID or full Multica issue URL for this UUID.')
        row = None
        for workspace in workspaces:
            candidate = _issue(command, env, workspace['id'], issue_ref, search=True)
            if candidate is not None:
                if row is not None:
                    raise WorkspaceError('Multica issue identifier is ambiguous. Give the full issue URL.')
                row = candidate
        if row is None:
            raise WorkspaceError('No exact Multica issue identifier was found in the accessible workspaces.')
    assert row is not None
    workspace = next(w for w in workspaces if w['id'] == row['workspace_id'])
    return row, workspace, name, command, env


MULTICA_READ = 'evolis_multica_read'
READ_ACTIONS = ('issue', 'comments', 'thread')
_COMMENT_LIMIT = 20
_COMMENT_CHARS = 2000


def _read_comments(command, env, issue, thread_id):
    filters = ['--roots-only'] if thread_id is None else ['--thread', thread_id, '--full']
    rows = _rows(_read_json([*command, '--workspace-id', issue['workspace_id'], 'issue', 'comment',
                            'list', issue['id'], *filters, '--output', 'json'], env), 'comments')
    by_id = {}
    for row in rows:
        cid, parent = row.get('id'), row.get('parent_id')
        if (not _uuid(cid) or cid in by_id or row.get('issue_id') != issue['id']
                or ('workspace_id' in row and row['workspace_id'] != issue['workspace_id'])
                or (parent is not None and (thread_id is None or not _uuid(parent)))
                or not isinstance(row.get('content'), str)):
            raise MulticaReadFailure('invalid_response')
        by_id[cid] = row
    if thread_id is not None:
        # Accept only a root ID returned by the list operation. Every returned
        # reply must belong to that root, not another thread on the same issue.
        if thread_id not in by_id or by_id[thread_id].get('parent_id') is not None:
            raise WorkspaceError('Multica did not return the requested comment thread root.')
        verified = {thread_id}
        for cid in by_id:
            path = set()
            while cid not in verified:
                if cid in path or cid not in by_id:
                    raise MulticaReadFailure('invalid_response')
                path.add(cid)
                cid = by_id[cid].get('parent_id')
            verified.update(path)
        rows = [by_id[thread_id], *(row for row in rows if row['id'] != thread_id)]

    comments = []
    for row in rows[:_COMMENT_LIMIT]:
        content = row['content']
        comment = {'id': row['id'], 'parent_id': row.get('parent_id'), 'content': content[:_COMMENT_CHARS]}
        if len(content) > _COMMENT_CHARS or row.get('content_truncated') is True:
            comment['content_truncated'] = True
        for key, limit in (('author_type', 40), ('created_at', 64)):
            if isinstance(row.get(key), str):
                comment[key] = row[key][:limit]
        if type(row.get('reply_count')) is int and row['reply_count'] >= 0:
            comment['reply_count'] = row['reply_count']
        comments.append(comment)
    return {'comments': comments, 'comments_truncated': len(rows) > _COMMENT_LIMIT}


def read_issue(profile_root, issue_ref, *, connection=None, workspace_id=None, action='issue', thread_id=None):
    """Return untrusted issue data, without an intake offer or a Run binding."""
    if action not in READ_ACTIONS or (action == 'thread' and not _uuid(thread_id)) or (
            action != 'thread' and thread_id is not None):
        raise WorkspaceError('Choose issue, comments, or thread; only thread takes a root comment UUID.')
    if not isinstance(issue_ref, str):
        raise WorkspaceError('Provide an exact Multica issue reference.')
    if issue_ref.startswith('https://'):
        if workspace_id is not None:
            raise WorkspaceError('A full issue URL already specifies its workspace.')
        identity = {'issue_url': issue_ref}
    else:
        identity = {'issue_id': issue_ref}
        if workspace_id is not None:
            identity['workspace_id'] = workspace_id
        if connection is not None:
            identity['connection'] = connection
        _inputs(identity)
    cfg = _active(_load(profile_root))
    row, workspace, name, command, env = _configured_issue(profile_root, cfg, identity, link_connection=connection)
    server = cfg['connections'][name]['server_url']
    if not _ISSUE_IDENTIFIER.fullmatch(row['identifier']):
        raise MulticaReadFailure('invalid_response')
    result = {'untrusted': True, 'connection': name, 'workspace_id': workspace['id'],
              'issue_id': row['id'], 'identifier': row['identifier'],
              'issue_url': f"{server}/{workspace['slug']}/issues/{row['id']}", 'status': row['status'][:160]}
    if action == 'issue':
        for key, limit in (('title', 1000), ('description', 24000)):
            if isinstance(value := row.get(key), str):
                result[key] = value[:limit]
                if len(value) > limit:
                    result[f'{key}_truncated'] = True
    else:
        result.update(_read_comments(command, env, row, thread_id))
    return result


def execute(root, snapshot, cwd, tool, args):
    bound = binding(snapshot)
    execution_scope = snapshot.get('execution_scope') or {}
    if execution_scope.get('tracker') == 'none':
        raise WorkspaceError('This Run does not use a Multica tracker.')
    if tool == BIND:
        expected = execution_scope.get('issue') or snapshot.get('control', {}).get('development_issue')

        # Routed Tasks may confirm the frozen selector, but cannot choose a
        # new URL (which would require discovery before proving equivalence).
        if args.keys() == {'issue_url'} and (expected is not None or (bound and 'connection' in bound)):
            raise WorkspaceError('Confirm the original routed issue with its issue_id and workspace_id, not a URL.')
        if args.keys() == {'issue_url'}:
            args = _identity_from_link(root, args['issue_url'])
        args = _inputs(args)
        if bound is None:
            if expected is not None:
                if (args.get('workspace_id', expected['workspace_id']) != expected['workspace_id']
                        or args.get('connection', expected.get('connection')) != expected.get('connection')
                        or args['issue_id'] not in (expected['issue_id'], expected['identifier'])):
                    raise WorkspaceError('The Run must bind the original routed issue.')
                return resolve_issue(root, args, cwd=cwd, bound=expected)
            if 'connection' in args:
                raise WorkspaceError('This Task cannot select a new Multica connection; use the original routed issue.')
            return _fetch(root, cwd, args)
        if (args.get('workspace_id', bound['workspace_id']) != bound['workspace_id']
                or args.get('connection', bound.get('connection')) != bound.get('connection')):
            raise WorkspaceError('This Run is already bound to a different Multica issue.')
        if not _uuid(args['issue_id']):
            # Recheck the alias in the bound workspace: it may have been reassigned.
            identity = {**args, 'workspace_id': bound['workspace_id']}
            result = (resolve_issue(root, identity, cwd=cwd, bound=bound) if 'connection' in bound
                      else _fetch(root, cwd, identity, bound))
            return {**result, 'already_bound': True}
        if args['issue_id'] != bound['issue_id']:
            raise WorkspaceError('This Run is already bound to a different Multica issue.')
        if 'connection' in bound or _load(root) is not None:
            command_for_bound(root, bound)
        return {**bound, 'already_bound': True}
    if args:
        raise WorkspaceError('Read uses the bound Run; do not pass issue or workspace overrides.')
    if bound is None:
        raise WorkspaceError('No Multica issue is bound to this Run. Use a Task with the bind tool first.')
    return resolve_issue(root, {k: bound[k] for k in ('workspace_id', 'issue_id')}, cwd=cwd, bound=bound,
                         details=tool == DETAILS)


def verify_receipt(snapshot, task_name, claim_id, metadata, _evidence):
    bound = binding(snapshot)
    if bound is None or metadata.get('issue_id') != bound['issue_id']:
        return ['Checkout requires this Run’s bound Multica issue.']
    binding_id = snapshot['control']['binding']['binding_id']
    task = next(node['task'] for node in snapshot['definition']['tasks'] if node['id'] == task_name)
    for entry in snapshot['decisions']:
        result = entry.get('result')
        if ((entry.get('kind'), entry.get('task_name'), entry.get('claim_id'), entry.get('binding_id'),
             entry.get('status'), entry.get('call_id'))
                == ('task_tool_finished', task_name, claim_id, binding_id, 'ok', metadata.get('call_id'))
                and entry.get('tool_name') in TOOLS.intersection(task['tools'])
                and not entry.get('late_after_stop') and not entry.get('late_after_takeover')
                and isinstance(result, dict)
                and all(result.get(k) == bound.get(k) for k in BINDING_IDENTITY)):
            return []
    return ['No successful Multica receipt for this Run under the current claim.']
