"""Profile-local integration settings; remote operations are read-only discovery."""

from contextlib import contextmanager
from http import HTTPStatus
import re
from secrets import compare_digest
from urllib.parse import parse_qs

from .dashboard import INTEGRATIONS
from .dashboard_runs import text
from ...connectors.multica.multica_integration import ROLE_NAME_PATTERN, credential_available, valid_role_name
from ...core.run_store import _writer_lock
from ...connectors.git.workspace import REPOSITORIES, github_repository, local_repository, repository_settings, save_repository_settings


_FIELDS = {'label', 'server_url', 'auth_type', 'cli_profile', 'cli_path', 'env_var', 'workspace_policy',
           'allowed_workspace_ids'}
_REPO_FIELDS = {'repository', 'repo_dir', 'workspace_root', 'default_workflow', 'allow_merge'}
_REPO_ACTIONS = {
    'repository-create': _REPO_FIELDS,
    'repository-update': _REPO_FIELDS | {'original'},
    'repository-delete': {'original'},
}
_ACTION_FIELDS = {
    'settings': {'enabled', 'default_connection'},
    'create': {'connection'} | _FIELDS,
    'update': {'connection'} | _FIELDS,
    'delete': {'connection'},
    'test': {'connection'},
    'workspaces': {'connection'},
    'agents': {'connection', 'workspace'},
    'bind': {'connection', 'workspace', 'role', 'agent', 'platform'},
    'unbind': {'connection', 'workspace', 'role'},
    'default-save': {'connection', 'workspace', 'project_id', 'repository'},
    'default-delete': {'connection', 'workspace'},
    **_REPO_ACTIONS,
}
_CHECKBOXES = {'enabled', 'allow_merge'}
_MAX_FORM_BYTES = 16 * 1024
_READ_ACTIONS = {'test', 'workspaces', 'agents'}
_PLATFORMS = {'windows': 'Windows', 'macos': 'macOS', 'linux': 'Linux'}


class _ConfigChanged(ValueError):
    pass


class _PlatformChoiceRequired(ValueError):
    def __init__(self, discovery):
        self.discovery = discovery


def _parse(data):
    source = data.decode('ascii')
    if re.search(r'%(?![a-fA-F0-9]{2})', source):
        raise ValueError('Invalid escape')
    values = parse_qs(source, keep_blank_values=True, strict_parsing=True, errors='strict', max_num_fields=12)
    if any(len(items) != 1 or '\x00' in items[0] for items in values.values()):
        raise ValueError('Invalid form values')
    return {key: items[0] for key, items in values.items()}


def _input(name, label, value='', *, required=False, pattern=None):
    constraint = f' pattern="{text(pattern)}"' if pattern is not None else ''
    return (f'<label>{label}<input name="{name}" value="{text(value)}"'
            f'{" required" if required else ""}{constraint}></label>')


def _select(name, label, options, selected='', *, required=False):
    choices = ''.join(f'<option value="{text(value)}"{" selected" if value == selected else ""}>{text(title)}</option>'
                      for value, title in options)
    return f'<label>{label}<select name="{name}"{" required" if required else ""}>{choices}</select></label>'


def _checkbox(name, label, checked=False):
    return (f'<label><span>{label}</span><input type="checkbox" name="{name}" value="1"'
            f'{" checked" if checked else ""}></label>')


def _form(path, token, action, label, *, content='', **fields):
    hidden = ''.join(f'<input type="hidden" name="{key}" value="{text(value)}">'
                     for key, value in {'token': token, 'action': action, **fields}.items())
    return (f'<form class="controls" method="post" action="{text(path)}">{hidden}{content}'
            f'<button type="submit">{label}</button></form>')


def _connection_fields(connection):
    auth = connection.get('auth', {})
    env_var = auth.get('env_var', '')
    credential_status = ''
    if env_var:
        status = '已检测到' if credential_available(env_var) else '未检测到可用凭据'
        credential_status = f'<small>当前凭据状态：{status}</small>'
    return (
        _input('label', '显示名称', connection.get('label', ''), required=True)
        + _input('server_url', '服务 URL', connection.get('server_url', ''), required=True)
        + _select('auth_type', '认证方式', [('cli_profile', 'Multica CLI Profile'), ('env', '环境变量引用')],
                  auth.get('type', 'cli_profile'))
        + _input('cli_profile', 'Multica CLI Profile 名称（留空使用 CLI 默认登录）', auth.get('cli_profile', ''))
        + _input('cli_path', 'Multica CLI 绝对路径（可选，例如 Windows 的 multica.exe）',
                 connection.get('cli_path', ''))
        + _input('env_var', '凭据环境变量名称', env_var) + credential_status
        + _select('workspace_policy', 'Workspace 范围', [('all', '所有可见 Workspace'), ('allowlist', '仅允许列表')],
                  connection.get('workspace_policy', 'all'))
        + _input('allowed_workspace_ids', '允许的 Workspace ID（用逗号或空格分隔）',
                 ', '.join(connection.get('allowed_workspace_ids', ())))
    )


def _default_fields(row):
    return (_input('project_id', 'Project ID（可选）', row.get('project_id') or '')
            + _input('repository', '默认仓库（owner/name）', row.get('repository', ''), required=True))


def _defaults(connection, name, form):
    body = '<h4>Workspace 默认仓库</h4><p>留空 Project ID 时，默认仓库适用于整个 Workspace。</p>'
    for wid, row in sorted(connection.get('defaults', {}).items()):
        body += (f'<div aria-label="Workspace 默认仓库 {text(wid)}"><p>Workspace <code>{text(wid)}</code></p>'
                 + form('default-save', '更新默认仓库', connection=name, workspace=wid, content=_default_fields(row))
                 + form('default-delete', '移除默认映射', connection=name, workspace=wid) + '</div>')
    return body + form('default-save', '保存 Workspace 默认仓库', connection=name,
                       content=_input('workspace', 'Workspace ID', required=True) + _default_fields({}))


def _repository_fields(row):
    return (_input('repository', 'GitHub 仓库（owner/name）或本地仓库（local:&lt;id&gt;）', row.get('repository', ''), required=True)
            + _input('repo_dir', '本地 Git 仓库根目录', row.get('repo_dir', ''), required=True)
            + _input('workspace_root', 'Run 工作区根目录', row.get('workspace_root', ''), required=True)
            + _input('default_workflow', '默认 Workflow ID（可选）', row.get('default_workflow', ''))
            + _checkbox('allow_merge', '允许此仓库请求合并（仍需审批与 GitHub 检查）', row.get('allow_merge') is True))


def _repositories(root, form):
    body = ('<section><h2>受信任的 Git 仓库</h2><p>路径可相对当前 Profile。工作区根目录必须在源仓库外。'
            '登记 local:&lt;id&gt; 时，默认 Workflow 留空且不要勾选合并；使用 local-git-workspace 启动。'
            '删除登记不会删除目录，也不会重新启用旧版授权。</p>')
    try:
        rows = repository_settings(root)
    except (OSError, ValueError):
        return body + '<p>无法读取仓库注册表，请在本机检查。</p></section>'
    if not rows:
        body += '<p>尚未登记仓库。</p>'
    for key, row in sorted(rows.items()):
        slug = text(row['repository'])
        body += (f'<article aria-label="仓库 {slug}"><h3>{slug}</h3>'
                 + form('repository-update', '保存仓库', original=key, content=_repository_fields(row))
                 + form('repository-delete', '删除仓库登记', original=key) + '</article>')
    return (body + '<article aria-label="新建仓库登记"><h3>新建仓库登记</h3>'
            + form('repository-create', '登记仓库', content=_repository_fields({})) + '</article></section>')


def _bindings(connection, name, form):
    rows = []
    for workspace, roles in sorted(connection['roles'].items()):
        for role, agent in sorted(roles.items()):
            remove = form('unbind', '移除角色绑定', connection=name, workspace=workspace, role=role)
            rows.append(f'<li><b>{text(role)}</b> · Workspace <code>{text(workspace)}</code> → '
                        f'{text(agent["label"])} (<code>{text(agent["agent_id"])}</code>, '
                        f'{text(agent["platform"])}){remove}</li>')
    return '<ul>' + ''.join(rows) + '</ul>' if rows else '<p>尚未绑定角色。</p>'


def _discovery(form, name, workspaces, workspace, agents):
    if workspaces is not None:
        if not workspaces:
            return '<p>没有可见的 Workspace。</p>'
        options = [('', '请选择 Workspace')] + [
            (row['id'], f'{row["name"] or row["slug"] or row["id"]} ({row["id"]})') for row in workspaces
        ]
        return form('agents', '查询 Agent', connection=name,
                    content=_select('workspace', 'Workspace', options, required=True))
    if agents is None:
        return ''
    heading = f'<h4>Workspace <code>{text(workspace)}</code> 的 Agent</h4>'
    if not agents:
        return heading + '<p>没有可见的 Agent。</p>'
    online = {True: '在线', False: '离线', None: '未知'}
    rows = ''.join(f'<li>{text(row["name"] or row["id"])} (<code>{text(row["id"])}</code>) · '
                   f'在线状态：{online[row.get("online")]} · Agent 状态：{text(row["status"] or "未知")} · '
                   f'平台：{text(row["platform"] or "未知")}</li>' for row in agents)
    listing = (heading + '<ul>' + rows + '</ul>'
               '<p>仅当选定 Agent 的平台未知时，选择已确认的操作系统。</p>')
    choices = [('', '请选择 Agent')] + [(row['id'], f'{row["name"] or row["id"]} ({row["id"]})') for row in agents]
    fields = (_select('agent', 'Agent', choices, required=True)
              + _input('role', '角色名称（小写字母开头，限小写字母、数字及连字符，最多 64 个字符）',
                       required=True, pattern=ROLE_NAME_PATTERN)
              + _select('platform', '平台（未知时选择）', [('', '使用已知平台'), *_PLATFORMS.items()]))
    return listing + form('bind', '保存角色绑定', connection=name, workspace=workspace, content=fields)


def _render(views, token, config, *, notice='', error='', discovery=('', None, '', None)):
    title = '集成配置'
    path = views.scope + INTEGRATIONS

    def form(action, label, **kwargs):
        return _form(path, token, action, label, **kwargs)

    profile = views.profile or views.queries.root.name
    body = (f'<p>当前 Profile：<strong>{text(profile)}</strong></p>'
            '<p>仅编辑此 Profile 的本机配置。测试连接和查询仅执行只读操作。'
            '请输入凭据引用，不要输入凭据本身。</p>')
    if notice:
        body += f'<p role="status">{notice}</p>'
    if error:
        body += f'<p role="alert">{error}</p>'
    if config is not None:
        discovered_name, workspaces, workspace, agents = discovery
        connections = config['connections']
        choices = [('', '未选择')] + [(name, name) for name in sorted(connections)]
        settings = (_checkbox('enabled', '启用 Multica', config['enabled'])
                    + _select('default_connection', '默认连接', choices, config['default_connection'] or ''))
        body += '<section><h2>Multica 设置</h2>' + form('settings', '保存设置', content=settings) + '</section>'
        if not config['enabled']:
            body += '<p>Multica 未启用。请启用后再测试或查询。</p>'
        body += '<section><h2>连接</h2>'
        if not connections:
            body += '<p>尚未配置连接。</p>'
        for name, connection in sorted(connections.items()):
            body += (f'<article aria-label="连接 {text(name)}"><h3>{text(name)}</h3>'
                     + form('update', '保存连接', connection=name, content=_connection_fields(connection))
                     + form('test', '测试连接', connection=name)
                     + form('workspaces', '查询 Workspace', connection=name))
            if name == discovered_name:
                body += _discovery(form, name, workspaces, workspace, agents)
            body += (_defaults(connection, name, form) + '<h4>角色绑定</h4>' + _bindings(connection, name, form)
                     + form('delete', '删除连接及角色绑定', connection=name) + '</article>')
        body += '</section><section><h2>新建连接</h2>' + form(
            'create', '创建连接', content=_input('connection', '连接 ID', required=True) + _connection_fields({})) + '</section>'
    else:
        body += '<p>无法读取 Multica 配置，请在本机检查。</p>'
    return views._page(title, body + _repositories(views.queries.root, form), switch_to=INTEGRATIONS)


def _connection_from_form(fields, previous):
    auth_type = fields['auth_type']
    if auth_type not in ('cli_profile', 'env'):
        raise ValueError('Unknown authentication method')
    ref = 'cli_profile' if auth_type == 'cli_profile' else 'env_var'
    value = fields[ref].strip()
    cli = fields['cli_path'].strip()
    return {
        **({'defaults': previous['defaults']} if 'defaults' in previous else {}),
        'label': fields['label'].strip(), 'server_url': fields['server_url'].strip(),
        'auth': {'type': auth_type, **({ref: value} if value or auth_type == 'env' else {})},
        'workspace_policy': fields['workspace_policy'],
        'allowed_workspace_ids': list(filter(None, re.split(r'[,\s]+', fields['allowed_workspace_ids']))),
        'roles': previous.get('roles', {}),
        **({'cli_path': cli} if cli else {}),
    }


def _apply(backend, root, config, action, fields):
    connections = config['connections']
    name = fields.get('connection', '').strip()
    workspace = fields.get('workspace', '')
    workspaces = agents = None
    if action == 'settings':
        config.update(enabled='enabled' in fields, default_connection=fields['default_connection'] or None)
    elif action == 'create':
        if name in connections:
            raise ValueError('Connection already exists')
        connections[name] = _connection_from_form(fields, {})
    elif name not in connections:
        raise ValueError('Connection no longer exists')
    elif action == 'update':
        connections[name] = _connection_from_form(fields, connections[name])
    elif action == 'delete':
        del connections[name]
        if config['default_connection'] == name:
            config['default_connection'] = None
    elif action == 'test':
        if backend.test_connection(root, name).get('ok') is not True:
            raise ValueError('Connection test failed')
        return '连接测试成功。', ('', None, '', None)
    elif action == 'workspaces':
        workspaces = backend.list_workspaces(root, name)
        return '已查询 Workspace。', (name, workspaces, '', None)
    elif action in ('agents', 'bind'):
        role = fields.get('role', '')
        if action == 'bind' and not valid_role_name(role):
            raise ValueError('Invalid role name')
        agents = backend.list_agents(root, name, workspace)
        if action == 'agents':
            return '已查询 Agent。', (name, None, workspace, agents)
        agent = next((row for row in agents if row['id'] == fields['agent']), None)
        selected = fields['platform']
        if agent is None or (selected and selected not in _PLATFORMS):
            raise ValueError('Invalid role or no such agent')
        observed = agent['platform'] if agent['platform'] in _PLATFORMS else None
        if (not observed and not selected) or (observed and selected and observed != selected):
            raise _PlatformChoiceRequired((name, None, workspace, agents))
        connections[name]['roles'].setdefault(workspace, {})[role] = {
            'agent_id': agent['id'], 'platform': observed or selected, 'label': agent['name'] or agent['id'],
        }
    elif action == 'unbind':
        roles = connections[name]['roles']
        del roles[workspace][fields['role']]
        if not roles[workspace]:
            del roles[workspace]
    elif action == 'default-save':
        connection = connections[name]
        repository, project = fields['repository'].strip(), fields['project_id'].strip()
        if (not github_repository(repository)
                or connection['workspace_policy'] == 'allowlist' and workspace not in connection['allowed_workspace_ids']):
            raise ValueError('Invalid default repository or workspace scope')
        connection.setdefault('defaults', {})[workspace] = {
            'repository': repository, **({'project_id': project} if project else {}),
        }
    elif action == 'default-delete':
        defaults = connections[name]['defaults']
        del defaults[workspace]
        if not defaults:
            del connections[name]['defaults']
    return '已保存本机配置。', (name, workspaces, workspace, agents)


@contextmanager
def _configuration_write(path):
    lock = path.with_suffix('.lock')
    lock.parent.mkdir(parents=True, exist_ok=True)

    def snapshot():
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return None

    # Unlike serial HTTP handling, this also coordinates separate Dashboard processes.
    # Start from the latest saved config after obtaining the stable lock.
    with _writer_lock(lock):
        previous = snapshot()

        def unchanged():
            if snapshot() != previous:
                raise _ConfigChanged

        yield unchanged


def integration_config_document(backend, root):
    import json
    from hashlib import sha256

    config = backend.load_config(root)
    encoded = json.dumps(config, ensure_ascii=False, indent=2, sort_keys=True)
    revision = sha256(str(root).encode() + b'\0' + encoded.encode()).hexdigest()
    return revision, encoded


def save_integration_document(backend, root, revision, encoded):
    import json

    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError('Duplicate JSON keys')
        return result

    candidate = json.loads(encoded, object_pairs_hook=unique)
    with _configuration_write(root / backend.CONFIG) as unchanged:
        if integration_config_document(backend, root)[0] != revision:
            return None
        unchanged()
        backend.save_config(root, candidate)
        return integration_config_document(backend, root)


def _save(backend, root, action, fields):
    with _configuration_write(root / backend.CONFIG) as unchanged:
        config = backend.load_config(root)
        notice, discovery = _apply(backend, root, config, action, fields)
        # Detect an out-of-band edit during a binding's read-only CLI calls.
        unchanged()
        backend.save_config(root, config)
    return notice, discovery, config


def _save_repositories(root, action, fields):
    with _configuration_write(root / REPOSITORIES) as unchanged:
        rows = repository_settings(root)
        previous = {}
        if action != 'repository-create':
            previous = rows.pop(fields['original'])
        slug = None
        if action != 'repository-delete':
            row = {key: fields[key].strip() for key in ('repository', 'repo_dir', 'workspace_root')}
            slug = row['repository']
            if slug.casefold() in rows:
                raise ValueError('Repository already exists')
            default = fields['default_workflow'].strip()
            if local_repository(slug):
                if 'allow_merge' in fields or default:
                    raise ValueError('Local repositories cannot grant merge or specify a delivery workflow.')
            else:
                row['allow_merge'] = 'allow_merge' in fields
                if slug.casefold() == fields.get('original'):
                    for key in ('git_author_name', 'git_author_email'):
                        if key in previous:
                            row[key] = previous[key]
                if default:
                    row['default_workflow'] = default
            rows[slug.casefold()] = row
        save_repository_settings(root, list(rows.values()), verify_repository=slug, before_replace=unchanged)


def integration_request(views, *, token, headers, origin, query, data):
    if headers.get('Sec-Fetch-Site') in ('cross-site', 'same-site'):
        return HTTPStatus.FORBIDDEN, b''
    if query:
        return HTTPStatus.BAD_REQUEST, b''
    fields = None
    action = ''
    if data is not None:
        if headers.get_all('Origin') != [origin] or headers.get('Sec-Fetch-Site') not in (None, 'same-origin'):
            return HTTPStatus.FORBIDDEN, b''
        # Loopback ports share a cookie jar. Cookies aren't part of Dashboard authentication.
        if (headers.get_all('Content-Type') != ['application/x-www-form-urlencoded']
                or any(key in headers for key in ('Authorization', 'Proxy-Authorization'))):
            return HTTPStatus.BAD_REQUEST, b''
        if len(data) > _MAX_FORM_BYTES:
            return HTTPStatus.REQUEST_ENTITY_TOO_LARGE, b''
        try:
            fields = _parse(data)
        except ValueError:
            return HTTPStatus.BAD_REQUEST, b''
        submitted = fields.pop('token', '')
        if not submitted.isascii() or not compare_digest(submitted, token):
            return HTTPStatus.FORBIDDEN, b''
        action = fields.pop('action', '')
        expected = _ACTION_FIELDS.get(action)
        if (expected is None or fields.keys() - expected or (expected - _CHECKBOXES) - fields.keys()
                or any(fields[key] != '1' for key in fields.keys() & _CHECKBOXES)):
            return HTTPStatus.BAD_REQUEST, b''

    from ...connectors.multica import multica_integration as backend

    root = views.queries.root
    if fields is None:
        try:
            config = backend.load_config(root)
        except (OSError, ValueError):
            return HTTPStatus.INTERNAL_SERVER_ERROR, _render(views, token, None, error='无法读取配置，请在本机检查。')
        return HTTPStatus.OK, _render(views, token, config)

    if action in _REPO_ACTIONS:
        status, notice, error = HTTPStatus.OK, '已保存仓库注册表。', ''
        try:
            _save_repositories(root, action, fields)
        except _ConfigChanged:
            status, notice, error = HTTPStatus.CONFLICT, '', '配置已变化。请刷新后重试。'
        except (OSError, ValueError, KeyError):
            status, notice, error = HTTPStatus.BAD_REQUEST, '', '未保存仓库。请检查仓库、Git origin 和工作区路径。'
        try:
            config = backend.load_config(root)
        except (OSError, ValueError):
            config = None
        return status, _render(views, token, config, notice=notice, error=error)

    try:
        if action in _READ_ACTIONS:
            config = backend.load_config(root)
            notice, discovery = _apply(backend, root, config, action, fields)
        else:
            notice, discovery, config = _save(backend, root, action, fields)
    except (OSError, ValueError, KeyError) as exc:
        # Never echo submitted values, CLI output or validation exceptions. Reload
        # the persisted state so rejected edits aren't reflected back to the browser.
        try:
            config = backend.load_config(root)
        except (OSError, ValueError):
            config = None
        status = HTTPStatus.BAD_REQUEST
        if isinstance(exc, _ConfigChanged):
            status = HTTPStatus.CONFLICT
            error = '配置已变化。请刷新后重试。'
        elif isinstance(exc, _PlatformChoiceRequired):
            return status, _render(views, token, config, error='请选择已确认的平台，或保留 Agent 的已知平台。',
                                   discovery=exc.discovery)
        elif action in _READ_ACTIONS and config is not None and not config['enabled']:
            error = '请先启用 Multica。'
        elif action in _READ_ACTIONS:
            error = '无法读取 Multica。请检查连接、凭据引用与 Workspace 权限。'
        else:
            error = '未保存更改。请检查输入及当前配置后重试。'
        return status, _render(views, token, config, error=error)
    return HTTPStatus.OK, _render(views, token, config, notice=notice, discovery=discovery)
