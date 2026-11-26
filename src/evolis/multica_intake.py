"""Attach a verified, read-only Multica issue to an existing Run."""

import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import urlsplit

from .workspace import WorkspaceError, _git

BIND = 'evolis_multica_issue_bind'
READ = 'evolis_multica_issue_read'
DETAILS = 'evolis_multica_issue_details'
TOOLS = frozenset((BIND, READ, DETAILS))
METHOD = 'evolis.multica_intake_receipt'
_UUID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')
_ISSUE_IDENTIFIER = re.compile(r'[A-Z0-9]{1,64}-[0-9]{1,20}')
_REPOSITORY = re.compile(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+')
_PROFILE = re.compile(r'[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,127}')
_SLUG = re.compile(r'[a-z0-9][a-z0-9-]{0,79}')


class MulticaReadFailure(WorkspaceError):
    """Fixed failure labels and numbers only; never expose argv or process output."""

    def __init__(self, kind, **codes):
        self.facts = {'kind': kind, **{k: v for k, v in codes.items() if type(v) is int}}
        detail = ', '.join(f'{k}={v}' for k, v in self.facts.items() if k != 'kind')
        suffix = f'{kind}, {detail}' if detail else kind
        super().__init__(f'Could not read the issue via the configured Multica CLI ({suffix}).')


def _uuid(value):
    return isinstance(value, str) and _UUID.fullmatch(value) is not None


def _issue_ref(value):
    return _uuid(value) or (isinstance(value, str) and _ISSUE_IDENTIFIER.fullmatch(value) is not None)


def _repo(value):
    return (isinstance(value, str) and _REPOSITORY.fullmatch(value)
            and not set(value.split('/')) & {'.', '..'})


def _url(value):
    try:
        u = urlsplit(value)
        if (u.scheme == 'https' and u.hostname and u.username is None and u.password is None
                and u.port != 0 and not u.query and not u.fragment
                and re.fullmatch(r'(?:/[a-zA-Z0-9_-]+)*/?', u.path)
                and all(ord(c) > 32 and c not in '\\%' for c in value)):
            return u
    except (ValueError, TypeError, AttributeError):
        pass
    raise WorkspaceError('Expected a canonical HTTPS Multica URL without credentials or query.')


def _config(root):
    # Operator-owned connection and scopes only; no active-issue singleton.
    try:
        cfg = json.loads((root / 'evolis' / 'multica.json').read_text(encoding='utf-8-sig'))
    except (OSError, ValueError) as exc:
        raise WorkspaceError('Missing or invalid Profile evolis/multica.json.') from exc
    if not isinstance(cfg, dict) or cfg.keys() - {'scopes', 'cli_path', 'cli_profile', 'server_url', 'intake_no_proxy'}:
        raise WorkspaceError('Invalid Multica connection or scopes.')
    if type(cfg.get('intake_no_proxy', False)) is not bool:
        raise WorkspaceError('Multica intake_no_proxy must be a boolean.')
    if cfg.get('intake_no_proxy') and 'server_url' not in cfg:
        raise WorkspaceError('Multica intake_no_proxy requires a configured server_url.')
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
    return _command_settings(_config(root))


def _command_settings(cfg):
    command = ['multica']
    if 'cli_path' in cfg:
        path = cfg['cli_path']
        if (not isinstance(path, str) or not Path(path).is_absolute()
                or Path(path).suffix.lower() in ('.cmd', '.bat')):
            raise WorkspaceError('Multica cli_path must be an absolute executable path, not a batch file.')
        command = [path]
    if 'cli_profile' in cfg:
        name = cfg['cli_profile']
        if not isinstance(name, str) or not _PROFILE.fullmatch(name) or name.endswith('.'):
            raise WorkspaceError('Invalid Multica cli_profile.')
        command += ['--profile', name]
    if 'server_url' in cfg:
        _url(cfg['server_url'])
        command += ['--server-url', cfg['server_url'].rstrip('/')]
    return cfg['scopes'], command


def _identity_from_link(root, link):
    cfg = _config(root)
    if 'server_url' not in cfg:
        raise WorkspaceError('This Profile has no trusted Multica server URL; use a confirmed workspace_id and issue_id.')
    configured, target = _url(cfg['server_url']), _url(link)
    prefix = configured.path.rstrip('/')
    if (target.hostname, target.port or 443) != (configured.hostname, configured.port or 443):
        raise WorkspaceError('The Multica link is outside the configured server.')
    route = re.fullmatch(re.escape(prefix) + r'/([^/]+)/issues/([^/]+)', target.path)
    if not route or not _SLUG.fullmatch(route[1]):
        raise WorkspaceError('Expected a full Multica issue link with a workspace for the configured server.')
    if not _issue_ref(route[2]):
        raise WorkspaceError('Expected a Multica issue UUID or issue identifier such as TEST-4 in the link.')
    matches = {s['workspace_id'] for s in cfg['scopes'] if s.get('workspace_slug') == route[1]}
    if len(matches) != 1:
        raise WorkspaceError(f'Multica workspace slug {route[1]} is not uniquely authorized by this Profile; no issue was queried.')
    return {'workspace_id': matches.pop(), 'issue_id': route[2]}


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


def _fetch(root, cwd, identity, bound=None, *, details=False):
    cfg = _config(root)
    scopes, command = _command_settings(cfg)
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
            cwd is None or s.get('repository', '').casefold() == bound.get('repository', '').casefold())]
    if not scopes:
        raise WorkspaceError('The Multica workspace or bound project is outside the configured scope.')
    scopes = _git_scopes(cwd, scopes)
    issue_ref = identity['issue_id']
    options = {}
    if cfg.get('intake_no_proxy'):
        # Derive the exception from operator-owned routing, never from tool arguments.
        # Keep the gateway, parent process, and all other tools' proxy behavior unchanged.
        host = _url(cfg['server_url']).hostname
        assert host is not None  # _url requires a hostname.
        env = dict(os.environ)
        current = env.get('NO_PROXY') or env.get('no_proxy', '')
        entries = [item.strip() for item in current.split(',') if item.strip()]
        if host not in {item.casefold() for item in entries}:
            entries.append(host)
        env['NO_PROXY'] = ','.join(entries)
        options['env'] = env
    try:
        response = subprocess.run([*command, '--workspace-id', identity['workspace_id'], 'issue', 'get',
                                   issue_ref, '--output', 'json'], capture_output=True,
                                  check=True, timeout=20, **options)
    except subprocess.CalledProcessError as exc:
        raise MulticaReadFailure('cli_exit', exit_code=exc.returncode) from exc
    except subprocess.TimeoutExpired as exc:
        raise MulticaReadFailure('timeout') from exc
    except OSError as exc:
        raise MulticaReadFailure('spawn_error', errno=exc.errno, winerror=getattr(exc, 'winerror', None)) from exc
    except (ValueError, subprocess.SubprocessError) as exc:
        raise MulticaReadFailure('subprocess_error') from exc
    # Decode stdout on this thread. On Windows, subprocess text mode decodes
    # inside reader threads and can lose the decoding exception. Stderr is not JSON.
    try:
        row = json.loads(response.stdout.decode('utf-8-sig'))
    except UnicodeDecodeError as exc:
        raise MulticaReadFailure('output_encoding') from exc
    except (ValueError, RecursionError) as exc:
        raise MulticaReadFailure('invalid_json') from exc
    if isinstance(row, dict) and 'issue' in row:
        row = row['issue']
    if (not isinstance(row, dict) or not _uuid(row.get('id'))
            or row.get('workspace_id') != identity['workspace_id'] or 'project_id' not in row
            or not all(isinstance(row.get(k), str) and row[k].strip() for k in ('identifier', 'status'))
            or row['id' if _uuid(issue_ref) else 'identifier'] != issue_ref):
        raise WorkspaceError('Multica did not return the requested issue identity and status.')
    if bound is not None and row['id'] != bound['issue_id']:
        raise WorkspaceError('This Run is already bound to a different Multica issue.')
    scope = next((s for s in scopes if s['project_id'] == row['project_id']), None)
    if scope is None:
        raise WorkspaceError('The Multica issue project is outside the configured scope.')
    result = {'workspace_id': identity['workspace_id'], 'issue_id': row['id'],
              'project_id': row['project_id'], 'identifier': row['identifier'],
              'issue_status': row['status']}
    if cwd is not None:
        result['repository'] = scope['repository']
    if details:
        if isinstance(row.get('description'), str) and len(row['description']) > 24000:
            raise WorkspaceError('Issue description exceeds the inline limit; consult the original issue.')
        result['issue_content'] = {key: value[:limit] for key, limit in (('title', 1000), ('description', 24000))
                                   if isinstance(value := row.get(key), str)}
    return result


def execute(root, snapshot, cwd, tool, args):
    bound = binding(snapshot)
    if tool == BIND:
        if args.keys() == {'issue_url'}:
            args = _identity_from_link(root, args['issue_url'])
        if (args.keys() not in ({'issue_id'}, {'workspace_id', 'issue_id'}) or not _issue_ref(args['issue_id'])
                or ('workspace_id' in args and not _uuid(args['workspace_id']))):
            raise WorkspaceError('Supply issue_url, or issue_id (UUID or issue identifier such as TEST-4) '
                                 'with an optional workspace_id UUID.')
        if bound is None:
            return _fetch(root, cwd, args)
        if args.get('workspace_id', bound['workspace_id']) != bound['workspace_id']:
            raise WorkspaceError('This Run is already bound to a different Multica issue.')
        if not _uuid(args['issue_id']):
            # Recheck the alias in the bound workspace: it may have been reassigned.
            result = _fetch(root, cwd, {**args, 'workspace_id': bound['workspace_id']}, bound)
            return {**result, 'already_bound': True}
        if args['issue_id'] != bound['issue_id']:
            raise WorkspaceError('This Run is already bound to a different Multica issue.')
        return {**bound, 'already_bound': True}
    if args:
        raise WorkspaceError('Read uses the bound Run; do not pass issue or workspace overrides.')
    if bound is None:
        raise WorkspaceError('No Multica issue is bound to this Run. Use a Task with the bind tool first.')
    return _fetch(root, cwd, {k: bound[k] for k in ('workspace_id', 'issue_id')}, bound, details=tool == DETAILS)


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
                and all(result.get(k) == bound[k] for k in ('workspace_id', 'issue_id', 'project_id'))):
            return []
    return ['No successful Multica receipt for this Run under the current claim.']
