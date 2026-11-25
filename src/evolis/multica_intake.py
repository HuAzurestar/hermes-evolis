"""Read exactly one operator-bound Multica issue for the opt-in pilot."""

import json
import re
import subprocess

from .workspace import WorkspaceError, _git

FLOW = 'evolis-multica-intake'
NODE = 'intake'
TOOL = 'evolis_multica_issue_read'
METHOD = 'evolis.multica_intake_receipt'
_POLICY_KEYS = {'workspace_id', 'project_id', 'issue_id', 'repository'}
_UUID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')
_REPOSITORY = re.compile(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+')


def read_issue(profile_root, cwd, args):
    # Task input is not authority. No server, credentials, command, or Git
    # destination may be supplied by the caller or the fetched issue body.
    try:
        policy = json.loads((profile_root / 'evolis' / 'multica-intake.json').read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise WorkspaceError('Missing or invalid Profile multica-intake.json.') from exc
    if (not isinstance(policy, dict) or set(policy) != _POLICY_KEYS
            or any(not isinstance(policy[key], str) for key in _POLICY_KEYS)
            or any(not _UUID.fullmatch(policy[key]) for key in _POLICY_KEYS - {'repository'})
            or not _REPOSITORY.fullmatch(policy['repository'])
            or set(policy['repository'].split('/')) & {'.', '..'}):
        raise WorkspaceError('Invalid Multica intake policy.')
    if args != {'issue_id': policy['issue_id']}:
        raise WorkspaceError('Expected the exact issue UUID authorized by the Profile.')
    repo = policy['repository']
    expected = {f'{prefix}{repo}{suffix}'.casefold()
                for prefix in ('https://github.com/', 'git@github.com:', 'ssh://git@github.com/')
                for suffix in ('', '.git')}
    # Both the configured origin and Git's effective fetch destination must
    # identify the authorized repository. Neither command contacts a remote.
    for command in (('config', '--get-all', 'remote.origin.url'), ('remote', 'get-url', '--all', 'origin')):
        origins = _git(cwd, *command).splitlines()
        if len(origins) != 1 or origins[0].casefold() not in expected:
            raise WorkspaceError('Bound Git origin does not match the authorized repository.')
    try:
        response = subprocess.run(
            ['multica', '--workspace-id', policy['workspace_id'], 'issue', 'get', policy['issue_id'],
             '--output', 'json'], capture_output=True, check=True, timeout=20,
            encoding='utf-8')
        row = json.loads(response.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise WorkspaceError('Could not read the authorized issue via the Multica CLI.') from exc
    if isinstance(row, dict) and 'issue' in row:
        row = row['issue']
    if (not isinstance(row, dict) or row.get('id') != policy['issue_id']
            or any(row.get(key) != policy[key] for key in ('workspace_id', 'project_id'))
            or not isinstance(row.get('identifier'), str) or not row['identifier'].strip()
            or not isinstance(row.get('status'), str) or not row['status'].strip()):
        raise WorkspaceError('Multica returned an issue outside the authorized binding or without status.')
    return {**policy, 'identifier': row['identifier'], 'issue_status': row['status']}


def verify_receipt(snapshot, task_name, claim_id, metadata, _evidence):
    if snapshot['definition']['id'] != FLOW or task_name != NODE:
        return ['Multica intake receipt is only valid for the pilot intake node.']
    binding_id = snapshot['control']['binding']['binding_id']
    for entry in snapshot['decisions']:
        if ((entry.get('kind'), entry.get('tool_name'), entry.get('task_name'), entry.get('claim_id'),
             entry.get('binding_id'), entry.get('status'), entry.get('call_id'))
                == ('task_tool_finished', TOOL, NODE, claim_id, binding_id, 'ok', metadata.get('call_id'))
                and not entry.get('late_after_stop') and not entry.get('late_after_takeover')
                and isinstance(entry.get('result'), dict)
                and entry['result'].get('issue_id') == metadata.get('issue_id')):
            return []
    return ['No successful Multica read for this issue under the current claim.']
