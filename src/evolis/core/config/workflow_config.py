"""Operator-owned workflow overrides and non-secret Run policy snapshots."""

from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
from typing import Any, cast

from ...connectors.multica import multica_integration as multica
from .profile_document import load_document
from .project_context import global_resources, load_projects
from ...connectors.git.workspace import EVOLIS, GENERIC, WorkspaceError, _unique_keys, github_repository, repository_merge_allowed

SCHEMA = 'evolis.workflow-config/v1'
MATH_PAPER = 'math-paper'
WORKFLOWS = (GENERIC, EVOLIS, MATH_PAPER)
DIRECTORY = Path('evolis/workflow-configs')
ROLES = ('reviewer', 'lean', 'writer', 'pdf-builder', 'maintainer')
_LANDING = ('landing_mode', 'merge_method', 'auto_ready_on_approve')
_REPOSITORY_LANDING = 'repository_landing'
_ROUTE = ('multica_connection', 'multica_cli_path', 'multica_server_url', 'multica_workspace_id')
_PAPER = ('lean_dir', 'tex_entry', 'reviewer_id', 'mode')
PAPER_LANDING = 'enable_paper_landing'
_FIELDS = {'schema', 'repository', 'roles', 'require_remote_preview', PAPER_LANDING, _REPOSITORY_LANDING,
           *_LANDING, *_ROUTE, *_PAPER}
_LIMIT = 65536


def _path(root, workflow):
    if workflow not in WORKFLOWS:
        raise WorkspaceError('Workflow does not support Profile configuration.')
    path = Path(root) / DIRECTORY / (workflow + '.json')
    if any(candidate.is_symlink() for candidate in (path, path.parent, path.parent.parent)):
        raise WorkspaceError('Refusing a redirected workflow configuration path.')
    return path


def _read(path):
    try:
        with path.open('rb') as stream:
            text = stream.read(_LIMIT + 1)
        if len(text) <= _LIMIT:
            data = json.loads(text.decode('utf-8-sig'), object_pairs_hook=_unique_keys)
            if isinstance(data, dict):
                return data
    except FileNotFoundError:
        if not path.is_symlink():
            return None
    except (OSError, ValueError, RecursionError):
        pass
    raise WorkspaceError('Missing or invalid workflow configuration data.') from None


def _valid_landing_choice(fields: dict[str, Any]) -> bool:
    return (fields.get('landing_mode', 'manual') in ('direct', 'manual', 'multica')
            and fields.get('merge_method', 'merge') in ('merge', 'squash', 'rebase'))


def _validate_repository_landing(override: dict[str, Any], workflow: str) -> None:
    raw = override.get(_REPOSITORY_LANDING, {})
    if not isinstance(raw, dict):
        raise WorkspaceError('Expected repository_landing keyed by GitHub repository slug.')
    seen: set[str] = set()
    for slug, value in cast(dict[object, object], raw).items():
        if (not isinstance(slug, str) or not github_repository(slug) or slug.casefold() in seen
                or not isinstance(value, dict)):
            raise WorkspaceError('Invalid or duplicate repository landing override.')
        fields = cast(dict[str, Any], value)
        if fields.keys() - set(_LANDING):
            raise WorkspaceError('Unknown repository landing policy fields.')
        seen.add(slug.casefold())
        if not _valid_landing_choice(fields) or type(fields.get('auto_ready_on_approve', True)) is not bool:
            raise WorkspaceError('Invalid repository landing mode, merge method, or Ready setting.')
        if (workflow == MATH_PAPER and override.get(PAPER_LANDING, True)
                and fields.get('merge_method', 'merge') != 'merge'):
            raise WorkspaceError('Protected paper landing requires the merge-commit method.')


def _landing_override(override: dict[str, Any], repository: str | None) -> dict[str, Any]:
    fields = {key: override[key] for key in _LANDING if key in override}
    if repository is not None:
        configured: dict[str, dict[str, Any]] = override.get(_REPOSITORY_LANDING, {})
        for slug, row in configured.items():
            if slug.casefold() == repository.casefold():
                fields.update(row)
                break
    return fields


def validate_override(payload, workflow) -> dict:
    """Validate an override without provider I/O; return a normalized copy."""
    if workflow not in WORKFLOWS:
        raise WorkspaceError('Workflow does not support Profile configuration.')
    if not isinstance(payload, dict) or payload.keys() - _FIELDS or payload.get('schema') != SCHEMA:
        raise WorkspaceError('Invalid workflow configuration schema or unknown fields.')
    result = deepcopy(payload)
    if 'repository' in result and not github_repository(result['repository']):
        raise WorkspaceError('Invalid workflow repository slug.')
    for key in ('auto_ready_on_approve', 'require_remote_preview', PAPER_LANDING):
        if key in result and type(result[key]) is not bool:
            raise WorkspaceError('Workflow policy flags must be JSON booleans.')
    if not _valid_landing_choice(cast(dict[str, Any], result)):
        raise WorkspaceError('Invalid workflow landing mode or merge method.')
    _validate_repository_landing(cast(dict[str, Any], result), cast(str, workflow))
    if ((workflow != MATH_PAPER and PAPER_LANDING in result) or
            (workflow == MATH_PAPER and result.get(PAPER_LANDING, True)
             and result.get('merge_method', 'merge') != 'merge')):
        raise WorkspaceError('Protected paper landing requires math-paper and the merge-commit method.')
    if 'multica_connection' in result and not multica._name(result['multica_connection']):
        raise WorkspaceError('Invalid Multica connection name.')
    if 'multica_workspace_id' in result and not multica._uuid(result['multica_workspace_id']):
        raise WorkspaceError('Invalid Multica workspace ID.')
    if 'multica_cli_path' in result:
        result['multica_cli_path'] = multica._cli_path(result['multica_cli_path'])
    if 'multica_server_url' in result:
        result['multica_server_url'] = multica._server(result['multica_server_url'])
    if 'roles' in result:
        roles = result['roles']
        if not isinstance(roles, dict) or roles.keys() - set(ROLES):
            raise WorkspaceError('Invalid workflow role names.')
        for name, entry in roles.items():
            if isinstance(entry, str):
                entry = roles[name] = {'agent_id': entry}
            if (not isinstance(entry, dict) or entry.keys() - {'agent_id', 'platform'}
                    or not multica._uuid(entry.get('agent_id'))
                    or ('platform' in entry and entry['platform'] not in ('macos', 'windows', 'linux'))):
                raise WorkspaceError('Invalid workflow role assignment.')
    if any(key in result for key in _PAPER):
        if workflow != MATH_PAPER:
            raise WorkspaceError('Paper settings require the math-paper workflow.')
        if 'mode' in result and result['mode'] not in ('full', 'paper_only'):
            raise WorkspaceError('Math-paper mode must be full or paper_only.')
        from ...workflows.math_paper.builtin_math_paper import _portable_path
        if ('lean_dir' in result and result['lean_dir'] != '.' and not _portable_path(result['lean_dir'])
                or 'tex_entry' in result and (not _portable_path(result['tex_entry'])
                                              or not result['tex_entry'].endswith('.tex'))
                or 'reviewer_id' in result and not multica._uuid(result['reviewer_id'])):
            raise WorkspaceError('Invalid math-paper path or reviewer identity.')
    return result


def inline_overrides(document: dict[str, object]) -> dict[str, dict[str, object]]:
    """Consume complete, schema-tagged overrides keyed by workflow; no field merging."""
    rows = document.pop('workflow_configs', {})
    if not isinstance(rows, dict):
        raise WorkspaceError('Expected workflow_configs mapping.')
    result: dict[str, dict[str, object]] = {}
    for workflow, payload in cast(dict[str, object], rows).items():
        value = cast(dict[str, object], validate_override(payload, workflow))
        if len(json.dumps(value, indent=2, allow_nan=False)) + 1 > _LIMIT:
            raise WorkspaceError('Workflow configuration exceeds the size limit.')
        result[workflow] = value
    return result


def _inline(root: Path, workflow: str) -> dict[str, object] | None:
    try:
        return inline_overrides(load_document(root)).get(workflow)
    except (ValueError, TypeError, RecursionError, OverflowError):
        raise WorkspaceError('Invalid evolis.yaml workflow configuration.') from None


def legacy_override(root: Path, workflow: str) -> dict[str, object] | None:
    """Read an actual legacy row for migration, without manufacturing a default."""
    path = _path(root, workflow)
    if path.exists() and not path.is_file():
        raise WorkspaceError('Expected a regular workflow configuration file.')
    data = cast(dict[str, object] | None, _read(path))
    if data is None:
        return None
    return cast(dict[str, object], validate_override(data, workflow))


def load_override(root, workflow):
    """Read the optional Profile file, not overrides supplied by a task."""
    path = _path(root, workflow)
    data = _inline(Path(cast(str | Path, root)), cast(str, workflow))
    if data is None:
        data = _read(path)
    return {'schema': SCHEMA} if data is None else validate_override(data, workflow)


def save_override(root, workflow, payload):
    """Validate and atomically publish a Profile-local override."""
    value = validate_override(payload, workflow)
    text = json.dumps(value, indent=2, ensure_ascii=True, allow_nan=False) + '\n'
    if len(text.encode('utf-8')) > _LIMIT:
        raise WorkspaceError('Workflow configuration exceeds the size limit.')
    path = _path(root, workflow)
    if _inline(Path(cast(str | Path, root)), cast(str, workflow)) is not None:
        raise WorkspaceError('Edit this workflow in evolis.yaml instead of writing a shadowed override.')
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(text)
        os.replace(temporary, path)
    except OSError:
        raise WorkspaceError('Could not save the workflow configuration.') from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return value


def _roles(source):
    return {name: {key: row[key] for key in ('agent_id', 'platform') if key in row}
            for name, row in source.items() if name in ROLES}


def _route(root, override, issue):
    """Resolve operator metadata; only issue admission can bind a live route."""
    route = {key: override[key] for key in _ROUTE if key in override}
    if issue and not issue.get('connection'):
        if route or 'roles' in override or override.get('landing_mode') == 'multica':
            raise WorkspaceError('Workflow Multica settings require a verified named Multica issue route.')
        return {}, _roles(issue.get('roles', {}))
    cfg = multica._load(root)
    if issue:
        name, workspace = issue['connection'], issue['workspace_id']
        if route.get('multica_connection', name) != name or route.get('multica_workspace_id', workspace) != workspace:
            raise WorkspaceError('Workflow Multica settings do not match the verified issue route.')
        if ('connection_fingerprint' not in issue and not route and 'roles' not in override
                and override.get('landing_mode') != 'multica'):
            # Compatibility with bindings that contain only route identity.
            return {'multica_connection': name, 'multica_workspace_id': workspace}, _roles(issue.get('roles', {}))
    else:
        name = None
        if cfg is not None and cfg['enabled']:
            name = route.get('multica_connection', cfg['default_connection'])
            if name is None and len(cfg['connections']) == 1:
                name = next(iter(cfg['connections']))
        workspace = route.get('multica_workspace_id')
        if not route and name is None:
            return {}, {}
    connection = multica._named(cfg, name)
    if workspace is not None and not multica._policy_allows(connection, workspace):
        raise WorkspaceError('The workflow workspace is outside the configured Multica connection scope.')
    cli = multica._effective_cli(connection.get('cli_path'))
    server = connection['server_url']
    if route.get('multica_cli_path', cli) != cli or route.get('multica_server_url', server) != server:
        raise WorkspaceError('Workflow CLI and server must match the verified Multica connection.')
    if (issue and 'connection_fingerprint' in issue
            and issue['connection_fingerprint'] != multica._bound_fingerprint(cfg, name, cli=cli)):
        raise WorkspaceError('The Multica connection changed after issue admission.')
    route.setdefault('multica_connection', name)
    route.setdefault('multica_server_url', server)
    if cli != 'multica':
        route.setdefault('multica_cli_path', cli)
    if workspace is not None:
        route.setdefault('multica_workspace_id', workspace)
    source = issue.get('roles', {}) if issue else connection['roles'].get(workspace, {})
    return route, _roles(source)


def load_effective(root, workflow, repository=None, project_context=None, *, issue=None) -> dict:
    """Resolve fallback → Project references → Workflow → matching repository override.

    Repository and issue, when supplied, have already been authorized by Run
    intake. An override may constrain them but cannot select a different scope.
    No environment credential is read and no provider command is run here.
    """
    root = Path(root)
    override = load_override(root, workflow)
    legacy = _read(root / 'evolis' / (workflow + '.json')) or {}
    if workflow == MATH_PAPER:
        paper = validate_override({'schema': SCHEMA, **{k: legacy[k] for k in _PAPER if k in legacy}}, workflow)
    else:
        paper = {}
    configured_repo = override.get('repository')
    resources = (deepcopy(project_context.get('resources', {})) if project_context is not None
                 else global_resources(load_projects(root)))
    inherited_repo = resources.get('repositories') if project_context is not None else None
    repository = repository or inherited_repo or configured_repo or legacy.get('repository')
    if repository is not None and not github_repository(repository):
        raise WorkspaceError('Invalid workflow repository slug.')
    if configured_repo is not None and (repository is None or configured_repo.casefold() != repository.casefold()):
        raise WorkspaceError('Workflow repository does not match the authorized repository.')
    if (workflow == MATH_PAPER and paper.keys() - {'schema'} and 'repository' in legacy
            and (not github_repository(legacy['repository']) or repository is None
                 or legacy['repository'].casefold() != repository.casefold())):
        # A singleton for a different repository cannot supply a human reviewer
        # or document paths here. A workflow override can supply its own policy.
        paper = {}
    landing_overrides = _landing_override(cast(dict[str, Any], override), cast(str | None, repository))
    route, roles = _route(root, {**override, **landing_overrides}, issue)
    roles.update(override.get('roles', {}))
    fields = {key: override[key] if key in override else paper[key]
              for key in _PAPER if key in override or key in paper}
    if workflow == MATH_PAPER:
        fields.setdefault('mode', 'full')
    paper_roles = ('writer', 'pdf-builder') if fields.get('mode') == 'paper_only' else ('lean', 'writer', 'pdf-builder')
    if fields.get('reviewer_id') in {roles[role]['agent_id'] for role in paper_roles if role in roles}:
        raise WorkspaceError('The human PDF reviewer cannot be a math-paper role Agent.')
    allow_merge = repository_merge_allowed(root, repository) if repository is not None else False
    if allow_merge is None:
        slug = legacy.get('repository')
        allow_merge = bool(isinstance(slug, str) and github_repository(slug) and repository is not None
                           and slug.casefold() == repository.casefold()
                           and legacy.get('allow_merge') is True)
    landing = {'landing_mode': 'direct' if allow_merge else 'manual',
               'merge_method': 'squash' if workflow == EVOLIS else 'merge', 'auto_ready_on_approve': True}
    landing.update(landing_overrides)
    if repository is not None:
        resources['repositories'] = repository
    return {'schema': SCHEMA, 'repository': repository, 'resources': resources, **fields, **route,
            'roles': roles, 'landing': landing,
            **({PAPER_LANDING: override[PAPER_LANDING]} if PAPER_LANDING in override else {}),
            'require_remote_preview': override.get('require_remote_preview', False) or (
                workflow == EVOLIS and (root / 'evolis' / 'preview.json').exists()),
            **({'project_context': deepcopy(project_context)} if project_context is not None else {})}


def frozen(snapshot):
    """Return only committed policy; never reread files for existing Runs."""
    return (snapshot.get('execution_scope') or {}).get('workflow_config') or {}
