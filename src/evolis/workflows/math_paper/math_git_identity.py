"""Cross-machine math role Git identity data and a read-only recipient check."""

import argparse
import json
from pathlib import Path
import re
import sys

from ...connectors.multica.multica_intake import _uuid
from ...core.config.environment import has_environment_override
from ...connectors.git import workspace
from ...connectors.git.workspace import (_configure_worktree_author, _git, _git_author,
                        _identity, _worktree_config_preflight, github_origin,
                        github_repository, repository_settings, require_github_origin)

IDENTITY = 'git_identity'
ROLES = ('lean', 'writer', 'pdf-builder')
SCOPE = ('repository', 'run_id', 'workspace_id', 'parent_issue_id', 'agent_id', 'role', 'round_number', 'attempt_number')
_MAX_NAME_CHARS = 160
_MAX_EMAIL_CHARS = 100
_MAX_JSON = 4096


def _public_pair(pair):
    if not isinstance(pair, dict) or pair.keys() != {'name', 'email'}:
        raise workspace.WorkspaceError('Expected a configured public Git identity.')
    name, email = pair['name'], pair['email']
    _git_author({'git_author_name': name, 'git_author_email': email})
    if len(name) > _MAX_NAME_CHARS or '@' in name or len(email) > _MAX_EMAIL_CHARS:
        raise workspace.WorkspaceError('Use a public Git display name and GitHub noreply address for math handoff.')
    return pair


def planned_identity(root, repository):
    """Freeze only the exact repository's operator-configured public pair."""
    row = repository_settings(root).get(repository.casefold(), {})
    pair = _git_author(row)
    return _public_pair(dict(zip(('name', 'email'), pair))) if pair else None


def _scope(scope):
    if (not isinstance(scope, dict) or scope.keys() != set(SCOPE)
            or not github_repository(scope['repository'])
            or not isinstance(scope['run_id'], str) or not re.fullmatch(r'[0-9a-f]{32}', scope['run_id'])
            or not all(_uuid(scope[k]) for k in ('workspace_id', 'parent_issue_id', 'agent_id'))
            or scope['role'] not in ROLES
            or any(type(scope[k]) is not int or scope[k] < 1 for k in ('round_number', 'attempt_number'))):
        raise workspace.WorkspaceError('Invalid Git Identity Handoff scope.')
    return {**scope, 'repository': scope['repository'].casefold()}


def envelope(scope, identity):
    result = {'version': 1, 'scope': _scope(scope)}
    if scope['role'] == 'pdf-builder':
        return {**result, 'mode': 'read-only'}
    return {**result, 'mode': 'validate-only', IDENTITY: _public_pair(identity) if identity is not None else None}


def encode(handoff):
    """Escape mention triggers without changing the JSON values on readback."""
    text = json.dumps(handoff, ensure_ascii=True, sort_keys=True)
    for char in '@<>&':
        text = text.replace(char, f'\\u{ord(char):04x}')
    return re.sub(r'(?i)(mention):', r'\1\\u003a', text)


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('Duplicate keys')
    return result


def validate_recipient(cwd, text, *, expected_scope, apply_worktree_override=False):
    """Validate trusted dispatch data against independent assignment and local Git.

    The envelope grants no authority. Only the separate operator opt-in can
    write isolated worktree identity; this never commits, rewrites or pushes.
    """
    if not isinstance(text, str) or not 0 < len(text) <= _MAX_JSON:
        raise workspace.WorkspaceError('Expected a bounded Git Identity Handoff JSON object.')
    try:
        handoff = json.loads(text, object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        raise workspace.WorkspaceError('Expected a Git Identity Handoff JSON object without duplicate keys.') from None
    scope = _scope(expected_scope)
    if (not isinstance(handoff, dict) or type(handoff.get('version')) is not int
            or handoff['version'] != 1 or _scope(handoff.get('scope')) != scope):
        raise workspace.WorkspaceError('Git Identity Handoff does not match the current role assignment.')
    expected = envelope(scope, handoff.get(IDENTITY))
    if handoff.keys() != expected.keys() or handoff.get('mode') != expected['mode']:
        raise workspace.WorkspaceError('Invalid Git Identity Handoff mode or fields.')
    # The internal Git runner sanitizes Git env. Do not bless a check that the
    # role's subsequent plain Git invocation could retarget or override.
    if has_environment_override(prefixes=('GIT_CONFIG', 'GIT_AUTHOR_', 'GIT_COMMITTER_'),
                                names={'GIT_DIR', 'GIT_WORK_TREE', 'GIT_COMMON_DIR', 'GIT_NAMESPACE'}):
        raise workspace.WorkspaceError('Clear Git environment overrides before validating the recipient checkout.')
    try:
        path = Path(cwd).resolve(strict=True)
        common, git_dir = _identity(path)
        url, repository = github_origin(path)
        if repository.casefold() != scope['repository']:
            raise workspace.WorkspaceError('Recipient Git origin does not match the assigned repository.')
        require_github_origin(path, url)
        if expected['mode'] == 'read-only':
            if apply_worktree_override:
                raise workspace.WorkspaceError('This role is read-only.')
            return {'mode': 'read-only', 'identity_checked': False}
        identity = expected[IDENTITY]
        if identity is None:
            raise workspace.WorkspaceError('No public Git identity was configured; stop before committing or publishing.')
        prefix = f'{identity["name"]} <{identity["email"]}> '
        if apply_worktree_override:
            if git_dir == common or _worktree_config_preflight(path, common):
                raise workspace.WorkspaceError(
                    'An isolated linked worktree with worktreeConfig already enabled is required.')
            _configure_worktree_author(path, common, git_dir, (identity['name'], identity['email']), False)
        try:
            matches = all(_git(path, 'var', key).startswith(prefix) for key in ('GIT_AUTHOR_IDENT', 'GIT_COMMITTER_IDENT'))
        except workspace.GitCommandFailure:
            matches = False
        if not matches:
            raise workspace.WorkspaceError(
                'Recipient author or committer differs from the handoff; obtain a scoped worktree-only override.')
    except (OSError, RuntimeError):
        raise workspace.WorkspaceError('Recipient checkout is unavailable.') from None
    return {'mode': 'validate-only', 'identity_checked': True}


def main(argv=None):
    parser = argparse.ArgumentParser(description='Validate one Git Identity Handoff JSON line on stdin.')
    parser.add_argument('--cwd', type=Path, default=Path.cwd())
    parser.add_argument('--apply-worktree-override', action='store_true',
                        help='Operator-only opt-in for the exact linked worktree; no commit or push.')
    for key in SCOPE:
        parser.add_argument('--' + key.replace('_', '-'), required=True,
                            type=int if key in ('round_number', 'attempt_number') else str)
    args = vars(parser.parse_args(argv))
    cwd = args.pop('cwd')
    override = args.pop('apply_worktree_override')
    try:
        result = validate_recipient(cwd, sys.stdin.read(_MAX_JSON + 1).strip(), expected_scope=args,
                                    apply_worktree_override=override)
    except workspace.WorkspaceError as exc:
        parser.exit(1, f'{exc}\n')
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == '__main__':
    sys.exit(main())
