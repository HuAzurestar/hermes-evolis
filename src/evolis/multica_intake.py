"""Attach a verified, read-only Multica issue to an existing Run."""

import json
from pathlib import Path
import re
import subprocess

from .workspace import WorkspaceError, _git

BIND = 'evolis_multica_issue_bind'
READ = 'evolis_multica_issue_read'
TOOLS = frozenset((BIND, READ))
METHOD = 'evolis.multica_intake_receipt'
_UUID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')
_REPOSITORY = re.compile(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+')
_PROFILE = re.compile(r'[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,127}')


def _uuid(value):
    return isinstance(value, str) and _UUID.fullmatch(value) is not None


def _repo(value):
    return (isinstance(value, str) and _REPOSITORY.fullmatch(value)
            and not set(value.split('/')) & {'.', '..'})


def _settings(root):
    # Operator-owned connection and scopes only; no active-issue singleton.
    try:
        cfg = json.loads((root / 'evolis' / 'multica.json').read_text(encoding='utf-8-sig'))
    except (OSError, ValueError) as exc:
        raise WorkspaceError('Missing or invalid Profile evolis/multica.json.') from exc
    if not isinstance(cfg, dict) or cfg.keys() - {'scopes', 'cli_path', 'cli_profile'}:
        raise WorkspaceError('Invalid Multica connection or scopes.')
    scopes = cfg.get('scopes')
    if not isinstance(scopes, list) or not scopes or any(
            not isinstance(s, dict) or set(s) not in (
                {'workspace_id', 'project_id'}, {'workspace_id', 'project_id', 'repository'})
            or not _uuid(s['workspace_id'])
            or (s['project_id'] is not None and not _uuid(s['project_id']))
            or ('repository' in s and not _repo(s['repository'])) for s in scopes):
        raise WorkspaceError('Invalid Multica scopes.')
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
    return scopes, command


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


def _fetch(root, cwd, identity, bound=None):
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
            cwd is None or s.get('repository', '').casefold() == bound.get('repository', '').casefold())]
    if not scopes:
        raise WorkspaceError('The Multica workspace or bound project is outside the configured scope.')
    scopes = _git_scopes(cwd, scopes)
    try:
        response = subprocess.run([*command, '--workspace-id', identity['workspace_id'], 'issue', 'get',
                                   identity['issue_id'], '--output', 'json'], capture_output=True,
                                  check=True, timeout=20, encoding='utf-8-sig')
        row = json.loads(response.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise WorkspaceError('Could not read the issue via the configured Multica CLI.') from exc
    if isinstance(row, dict) and 'issue' in row:
        row = row['issue']
    if (not isinstance(row, dict) or row.get('id') != identity['issue_id']
            or row.get('workspace_id') != identity['workspace_id'] or 'project_id' not in row
            or not all(isinstance(row.get(k), str) and row[k].strip() for k in ('identifier', 'status'))):
        raise WorkspaceError('Multica did not return the requested issue identity and status.')
    scope = next((s for s in scopes if s['project_id'] == row['project_id']), None)
    if scope is None:
        raise WorkspaceError('The Multica issue project is outside the configured scope.')
    result = {**identity, 'project_id': row['project_id'], 'identifier': row['identifier'],
              'issue_status': row['status']}
    if cwd is not None:
        result['repository'] = scope['repository']
    return result


def execute(root, snapshot, cwd, tool, args):
    bound = binding(snapshot)
    if tool == BIND:
        if (args.keys() not in ({'issue_id'}, {'workspace_id', 'issue_id'})
                or not all(_uuid(v) for v in args.values())):
            raise WorkspaceError('Supply a Multica issue_id UUID and, optionally, a workspace_id UUID.')
        if bound is None:
            return _fetch(root, cwd, args)
        if any(bound[k] != value for k, value in args.items()):
            raise WorkspaceError('This Run is already bound to a different Multica issue.')
        return {**bound, 'already_bound': True}
    if args:
        raise WorkspaceError('Read uses the bound Run; do not pass issue or workspace overrides.')
    if bound is None:
        raise WorkspaceError('No Multica issue is bound to this Run. Use a Task with the bind tool first.')
    return _fetch(root, cwd, {k: bound[k] for k in ('workspace_id', 'issue_id')}, bound)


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
