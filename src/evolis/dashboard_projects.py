"""Manual, Profile-local project registry management."""

from dataclasses import asdict
from hashlib import sha256
from http import HTTPStatus
import json
from pathlib import Path
from secrets import compare_digest
import stat
from tempfile import NamedTemporaryFile

from .dashboard import PROJECTS_PATH
from .dashboard_multica import _ConfigChanged, _configuration_write, _parse as parse_form
from .dashboard_runs import text
from .project_context import PROJECTS, _key, _parse as validate_registry
from .project_discovery import list_agents, list_runtimes, list_workspaces
from .multica_integration import MulticaReadFailure
from .run_store import _replace
from .workspace import _unique_keys

_FIELDS = {'project', 'revision'}
_ACTION_FIELDS = {'create': _FIELDS | {'entry'}, 'update': _FIELDS | {'entry'},
                  'delete': _FIELDS | {'confirm'}, 'discover': _FIELDS, 'import': _FIELDS}


def _check_paths(path):
    # Do not follow linked Profile storage, the registry, or the writer lock.
    if path.parent.resolve() != path.parent:
        raise ValueError('Linked registry directory')
    for entry in (path, path.with_suffix('.lock')):
        try:
            mode = entry.lstat().st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(mode):
            raise ValueError('Expected a regular registry or lock file')


def _snapshot(path):
    _check_paths(path)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None, {'projects': {}}
    registry = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_keys)
    validate_registry(registry)
    return raw, registry


def _revision(path, raw):
    # Bind the revision to the Profile even when two registries are identical.
    version = b'\x00' if raw is None else b'\x01' + raw
    return sha256(str(path).encode('utf-8') + b'\x00' + version).hexdigest()


def _save(path, action, fields):
    project = _key(fields['project'])
    entry = None
    if action == 'delete':
        if fields['confirm'] != '1':
            raise ValueError('Deletion requires confirmation')
    else:
        entry = json.loads(fields['entry'], object_pairs_hook=_unique_keys)
        # Reject invalid submissions before creating the registry directory/lock.
        validate_registry({'projects': {project: entry}})

    _check_paths(path)
    with _configuration_write(path) as unchanged:
        raw, registry = _snapshot(path)
        if fields['revision'] != _revision(path, raw):
            raise _ConfigChanged
        projects = registry['projects']
        if (project in projects) == (action == 'create'):
            raise _ConfigChanged
        if action == 'delete':
            del projects[project]
        else:
            projects[project] = entry
        # Validate the entire candidate, including uniqueness across entries.
        validate_registry(registry)
        temporary = None
        try:
            with NamedTemporaryFile(prefix='.projects-', suffix='.tmp', dir=path.parent,
                                    mode='w', encoding='utf-8', delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(registry, stream, indent=2)
                stream.write('\n')
            _check_paths(path)
            unchanged()
            _replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


def _discover(root, path, fields, *, save=False):
    raw, registry = _snapshot(path)
    if fields['revision'] != _revision(path, raw):
        raise _ConfigChanged
    entry = registry['projects'][_key(fields['project'])]
    links = entry.get('multica', [])
    # Bound request latency across multiple Profile-owned connections.
    routes = sorted({(link['connection'], link['workspace_id']) for link in links})
    if len(routes) != 1:
        raise ValueError('Select a project with one Multica workspace.')
    connection, workspace_id = routes[0]
    workspaces = [asdict(row) for row in list_workspaces(root, connection) if row.id == workspace_id]
    if not workspaces:
        raise MulticaReadFailure('workspace_not_accessible')
    discovery = {
        'workspaces': workspaces,
        'agents': [asdict(row) for row in list_agents(root, connection, workspace_id)],
        'hosts': [asdict(row) for row in list_runtimes(root, connection, workspace_id)],
    }
    if save:
        entry['multica_inventory'] = {
            'connection': connection, 'workspace_id': workspace_id,
            'agent_ids': sorted(row['id'] for row in discovery['agents']),
            'runtime_ids': sorted(row['id'] for row in discovery['hosts']),
        }
        # Reuse stale-checking and atomic Profile writes after the network read.
        _save(path, 'update', {**fields, 'entry': json.dumps(entry)})
    return discovery


def _render(views, token, path, *, message='', error=False, discovery=None):
    target = views.scope + PROJECTS_PATH
    profile = views.profile or views.queries.root.name
    body = (f'<p>当前 Profile：<strong>{text(profile)}</strong></p>'
            '<p>手动管理本机项目注册表。仅填写仓库名称、资源引用和 Multica 路由 ID，不要输入凭据。'
            '更改仅影响后续运行，不会修改已保存的运行。</p>')
    if message:
        body += f'<p role="{"alert" if error else "status"}">{text(message)}</p>'
    if discovery is not None:
        body += '<section><h2>Multica 资源状态（只读）</h2><pre>' + text(json.dumps(
            discovery, ensure_ascii=False, indent=2)) + '</pre></section>'
    try:
        raw, registry = _snapshot(path)
    except (OSError, ValueError, TypeError, RuntimeError):
        return False, views._page('项目', body + '<p role="alert">无法读取项目注册表，请在本机检查。</p>',
                                  switch_to=PROJECTS_PATH)

    revision = _revision(path, raw)

    def form(action, project, content, label):
        fields = {'token': token, 'revision': revision, 'action': action}
        if project is not None:
            fields['project'] = project
        hidden = ''.join(f'<input type="hidden" name="{key}" value="{text(value)}">'
                         for key, value in fields.items())
        return (f'<form method="post" action="{text(target)}">{hidden}{content}'
                f'<button type="submit">{label}</button></form>')

    def editor(entry):
        return ('<label>项目 JSON <textarea name="entry" rows="8" cols="64" required spellcheck="false">'
                + text(json.dumps(entry, indent=2)) + '</textarea></label>')

    body += '<section><h2>已注册项目</h2>'
    if not registry['projects']:
        body += '<p>尚未注册项目。</p>'
    for project, entry in sorted(registry['projects'].items()):
        body += (f'<article><h3>{text(project)}</h3>' + form('update', project, editor(entry), '保存项目')
                 + ((form('discover', project, '', '刷新 Multica 状态')
                     + form('import', project, '', '导入 Multica 资源 ID')) if entry.get('multica') else '')
                 + form('delete', project,
                        f'<label><input type="checkbox" name="confirm" value="1" required>确认删除 {text(project)}</label>',
                        '删除项目') + '</article>')
    body += ('</section><section><h2>新建项目</h2>'
             + form('create', None, '<label>项目 ID <input name="project" required maxlength="64" '
                    'pattern="[a-z0-9][a-z0-9_\\-]{0,63}"></label>'
                    + editor({'repositories': {'main': 'owner/repository'}, 'defaults': {'repositories': 'main'}}),
                    '创建项目') + '</section>')
    return True, views._page('项目', body, switch_to=PROJECTS_PATH)


def project_request(views, *, token, headers, origin, query, data):
    origins = headers.get_all('Origin', [])
    fetch_site = headers.get_all('Sec-Fetch-Site', [])
    if (origins and origins != [origin]) or fetch_site not in ([], ['none'], ['same-origin']):
        return HTTPStatus.FORBIDDEN, b''
    if query:
        return HTTPStatus.BAD_REQUEST, b''
    path = views.queries.root / PROJECTS
    if data is None:
        readable, body = _render(views, token, path)
        return (HTTPStatus.OK if readable else HTTPStatus.INTERNAL_SERVER_ERROR), body
    if origins != [origin] or fetch_site == ['none']:
        return HTTPStatus.FORBIDDEN, b''
    if (headers.get_all('Content-Type') != ['application/x-www-form-urlencoded']
            or any(key in headers for key in ('Authorization', 'Proxy-Authorization'))):
        return HTTPStatus.BAD_REQUEST, b''
    try:
        fields = parse_form(data)
    except ValueError:
        return HTTPStatus.BAD_REQUEST, b''
    submitted = fields.pop('token', '')
    if not submitted.isascii() or not compare_digest(submitted, token):
        return HTTPStatus.FORBIDDEN, b''
    action = fields.pop('action', '')
    if action not in _ACTION_FIELDS or fields.keys() != _ACTION_FIELDS[action]:
        return HTTPStatus.BAD_REQUEST, b''

    status, message, discovery = HTTPStatus.OK, '已保存项目注册表。', None
    try:
        if action in ('discover', 'import'):
            discovery = _discover(views.queries.root, path, fields, save=action == 'import')
            message = ('已保存 Multica 资源 ID；未授予新权限。' if action == 'import'
                       else '已读取 Multica 项目资源；未修改配置。')
        else:
            _save(path, action, fields)
    except _ConfigChanged:
        status, message = HTTPStatus.CONFLICT, '项目或注册表已变化。请检查当前配置后重试。'
    except MulticaReadFailure:
        status, message = HTTPStatus.BAD_GATEWAY, '无法读取此 Multica 工作区的资源。'
    except (ValueError, KeyError, TypeError, RecursionError):
        status, message = HTTPStatus.BAD_REQUEST, '未保存更改。请检查项目 JSON、ID 和路由是否有效且唯一。'
    except (OSError, RuntimeError):
        status, message = HTTPStatus.INTERNAL_SERVER_ERROR, '未保存更改。请在本机检查项目注册表。'
    _, body = _render(views, token, path, message=message, error=status != HTTPStatus.OK, discovery=discovery)
    return status, body
