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
from ...core.config.project_context import (
    PROJECTS, PROJECTS_YAML, RESOURCE_KINDS, validate_context_key,
    validate_project_registry as validate_registry,
)
from ...core.config.project_discovery import list_agents, list_runtimes, list_workspaces
from ...connectors.multica.multica_integration import MulticaReadFailure
from ...core.run_store import _replace
from ...connectors.git.workspace import _unique_keys

_FIELDS = {'project', 'revision'}
_ACTION_FIELDS = {'create': _FIELDS | {'entry'}, 'update': _FIELDS | {'entry'},
                  'delete': _FIELDS | {'confirm'}, 'discover': _FIELDS, 'import': _FIELDS}


def _check_paths(path):
    # Do not follow linked Profile storage, the registry, or the writer lock.
    if path.parent.resolve() != path.parent:
        raise ValueError('Linked registry directory')
    yaml_path = path.with_name(PROJECTS_YAML.name)
    if yaml_path.exists() or yaml_path.is_symlink():
        raise ValueError('The YAML project registry is managed outside the Dashboard')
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
    project = validate_context_key(fields['project'])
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


def project_workspace_routes(entry):
    return {(link['connection'], link['workspace_id']) for link in entry.get('multica', [])}


def load_project_editor(root, project=None):
    path = root / PROJECTS
    raw, registry = _snapshot(path)
    entry = None if project is None else registry['projects'][validate_context_key(project)]
    return _revision(path, raw), None if entry is None else json.dumps(entry, ensure_ascii=True, indent=2)


def save_project_editor(root, action, project, revision, entry):
    fields = {'project': project, 'revision': revision}
    fields.update({'confirm': '1'} if action == 'delete' else {'entry': entry})
    try:
        _save(root / PROJECTS, action, fields)
    except _ConfigChanged:
        return False
    return True


def _discover(root, path, fields, *, save=False):
    raw, registry = _snapshot(path)
    if fields['revision'] != _revision(path, raw):
        raise _ConfigChanged
    entry = registry['projects'][validate_context_key(fields['project'])]
    # Bound request latency across multiple Profile-owned connections.
    routes = project_workspace_routes(entry)
    if len(routes) != 1:
        raise ValueError('Select a project with one Multica workspace.')
    connection, workspace_id = next(iter(routes))
    workspaces = [asdict(row) for row in list_workspaces(root, connection) if row.id == workspace_id]
    if not workspaces:
        raise MulticaReadFailure('workspace_not_accessible')
    discovery = {
        'route': (connection, workspace_id),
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


def project_resources(root, project, revision, *, save):
    try:
        result = _discover(root, root / PROJECTS, {'project': project, 'revision': revision}, save=save)
    except _ConfigChanged:
        return None
    return {'workspace_id': result['route'][1], 'agent_ids': sorted(row['id'] for row in result['agents']),
            'runtime_ids': sorted(row['id'] for row in result['hosts']), 'imported': save}


def _ref(value):
    return f'<code>{text(value)}</code>' if value is not None else '—'


def _inheritance(global_defaults, entry, workflow=None):
    project_defaults = entry.get('defaults', {})
    overrides = entry.get('workflow_configs', {}).get(workflow, {})
    rows = []
    for resource in RESOURCE_KINDS:
        layers = [('Global', global_defaults.get(resource)), ('Project', project_defaults.get(resource)),
                  ('workflow_configs', overrides.get(resource))]
        source, value = next(((source, val) for source, val in reversed(layers) if val is not None),
                             (None, None))
        resolved = _ref(value)
        if resource == 'repositories' and value is not None:
            slug = entry['repositories'].get(value)
            resolved += f' → {_ref(slug)}' if slug is not None else '（本项目未注册此别名）'
        rows.append(f'<tr><th scope="row">{resource}</th>'
                    + ''.join(f'<td>{_ref(val)}</td>' for _, val in layers)
                    + f'<td>{resolved}</td><td>{source or "未设置"}</td></tr>')
    heading = '项目默认值（无工作流覆盖）' if workflow is None else f'工作流配置：{_ref(workflow)}'
    return (f'<table><caption>{heading}</caption><thead><tr><th scope="col">资源</th>'
            '<th scope="col">Global</th><th scope="col">Project</th><th scope="col">workflow_configs</th>'
            '<th scope="col">Run 预览</th><th scope="col">来源</th></tr></thead><tbody>'
            + ''.join(rows) + '</tbody></table>')


def _resource_table(title, columns, rows):
    if not rows:
        return f'<p>{title}：无</p>'
    return (f'<table><caption>{title}</caption><thead><tr>'
            + ''.join(f'<th scope="col">{label}</th>' for label in columns)
            + '</tr></thead><tbody>'
            + ''.join('<tr>' + ''.join(f'<td>{text(val) if val is not None else "未知"}</td>' for val in row)
                      + '</tr>' for row in rows) + '</tbody></table>')


def _live_status(discovery):
    return ('<section><h5>Multica 实时状态（本次查询）</h5>'
            '<p>名称、状态和平台仅供查看，不会保存，也不能证明运行就绪。</p>'
            + _resource_table('工作区', ('名称', '标识', 'ID'),
                              [(row['name'], row['slug'], row['id']) for row in discovery['workspaces']])
            + _resource_table('Agent', ('名称', 'ID', 'Runtime ID', '状态', '平台'),
                              [(row['name'], row['id'], row['runtime_id'], row['status'], row['platform'])
                               for row in discovery['agents']])
            + _resource_table('Runtime', ('名称', 'ID', '状态', '平台'),
                              [(row['name'], row['id'], row['status'], row['platform'])
                               for row in discovery['hosts']]) + '</section>')


def _inventory(entry, project, form, discovery):
    body = ('<section><h4>Multica 资源</h4><h5>已保存的资源清单（仅 ID）</h5>'
            '<p>清单不是实时状态，也不会授予权限。</p>')
    if (inventory := entry.get('multica_inventory')) is not None:
        body += ''.join(
            f'<p>{label}：' + (', '.join(_ref(val) for val in values) or '无') + '</p>'
            for label, values in (('Agent ID', inventory['agent_ids']), ('Runtime ID', inventory['runtime_ids'])))
    else:
        body += '<p>尚未导入资源 ID。</p>'
    routes = project_workspace_routes(entry)
    if len(routes) == 1:
        connection, workspace_id = next(iter(routes))
        body += (f'<p>已绑定的工作区：{_ref(workspace_id)}（连接：{_ref(connection)}）</p>'
                 '<p>刷新只读取当前状态；导入会重新查询并替换此项目已保存的 Agent 和 Runtime ID。</p>'
                 + form('discover', project, '', '刷新 Multica 状态')
                 + form('import', project, '', '导入 Multica 资源 ID'))
        body += (_live_status(discovery) if discovery is not None and discovery['route'] in routes
                 else '<p>尚未查询实时状态。使用「刷新 Multica 状态」查看。</p>')
    else:
        body += '<p>刷新和导入仅适用于绑定到唯一 Multica 工作区的项目。</p>'
    return body + '</section>'


def _render(views, token, path, *, message='', error=False, discovery=None, discovery_project=None):
    target = views.scope + PROJECTS_PATH
    profile = views.profile or views.queries.root.name
    body = (f'<p>当前 Profile：<strong>{text(profile)}</strong></p>'
            '<p>手动管理本机项目注册表。仅填写仓库名称、资源引用和 Multica 路由 ID，不要输入凭据。'
            '更改仅影响后续运行，不会修改已保存的运行。</p>')
    if message:
        body += f'<p role="{"alert" if error else "status"}">{text(message)}</p>'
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

    global_defaults = registry.get('global', {})
    body += ('<section><h2>Global → Project → workflow_configs → Run</h2>'
             '<p>Global 是 Profile 的默认引用。Project 默认值覆盖 Global，所选 workflow_configs 再覆盖 Project。'
             'Run 预览仅显示当前配置，不代表已启动的运行；实际仓库以启动时授权的选择为准。'
             'Run 在创建时冻结最终引用与主机策略，不会随注册表更新。</p><h3>Global 默认值（只读）</h3><dl>'
             + ''.join(f'<dt>{kind}</dt><dd>{_ref(global_defaults.get(kind))}</dd>' for kind in RESOURCE_KINDS)
             + '</dl></section><section><h2>已注册项目</h2>')
    if not registry['projects']:
        body += '<p>尚未注册项目。</p>'
    for project, entry in sorted(registry['projects'].items()):
        body += (f'<article><h3>{text(project)}</h3><h4>继承与来源</h4>'
                 + _inheritance(global_defaults, entry)
                 + ''.join(_inheritance(global_defaults, entry, workflow)
                           for workflow in sorted(entry.get('workflow_configs', {})))
                 + _inventory(entry, project, form, discovery if project == discovery_project else None)
                 + form('update', project, editor(entry), '保存项目')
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
        if action in ('discover', 'import'):
            message = '未保存更改。请检查项目是否绑定到唯一 Multica 工作区，以及返回的资源 ID 是否有效。'
    except (OSError, RuntimeError):
        status, message = HTTPStatus.INTERNAL_SERVER_ERROR, '未保存更改。请在本机检查项目注册表。'
    _, body = _render(views, token, path, message=message, error=status != HTTPStatus.OK,
                      discovery=discovery, discovery_project=fields['project'])
    return status, body
