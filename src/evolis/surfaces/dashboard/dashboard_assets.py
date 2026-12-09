"""Profile-local Workflow settings and explicit, revision-bound asset updates."""
from hashlib import sha256
from hmac import compare_digest
from http import HTTPStatus
import json
from pathlib import Path
from types import SimpleNamespace
import re
import sys
from typing import Callable
from urllib.parse import urlencode

from ...core.assets.asset_install import ASSET_ID, AssetManager, _bytes
from .dashboard_multica import _form, _parse
from .dashboard_runs import link, text
from evolis.adapters.hermes.lifecycle import Installation, LifecycleError, child, inspect, lifecycle
from ...adapters.hermes.lifecycle_payload import PLUGIN_RECEIPT, _plugin_files, _plugin_receipt, _version, payload_plan
from ...core.config.profile import is_managed
from evolis.core.config import workflow_config as config
from evolis.connectors.multica.multica_integration import MulticaReadFailure
from ...core.query import QueryNotFound
from ...core.workflow import WorkflowLoadError
from ...connectors.git.workspace import _unique_keys


UPDATE = '/asset-update'
WORKFLOWS = '/platform-preview/workflows'
CONFIG_ROUTE = re.compile(r'(?:/p/[^/]+)?' + WORKFLOWS + r'/([a-z][a-z0-9-]*)/configuration')
UPDATE_ROUTE = re.compile(r'(?:/p/[^/]+)?' + UPDATE)
_STATES = {'available': '未安装 · available', 'installed': '已安装 · installed',
           'missing': '已登记但缺失 · missing', 'conflict': '冲突 · conflict',
           'modified': '本地改动 · modified', 'customized': '自定义 · customized',
           'update available': '可更新 · update available', 'newer': '较新版本 · newer',
           'unmanaged': '本地模板 · unmanaged'}


def _plugin_info(root, version):
    plugin = child(child(root, 'plugins'), 'evolis')
    receipt = _plugin_receipt(child(plugin, PLUGIN_RECEIPT))
    _, states = payload_plan(plugin)
    installed = receipt['version'] if receipt else None
    previous, bundled = _version(installed), _version(version)
    if installed is None and not _plugin_files(plugin):
        state = 'available'
    elif previous is not None and bundled is not None and previous > bundled:
        state = 'newer'
    elif 'missing' in states.values():
        state = 'missing'
    elif installed != version or 'legacy' in states.values():
        state = 'update available'
    else:
        state = 'installed'
    return dict(kind='plugin', name='evolis', state=state, installed=installed, bundled=version)


def _plugin_candidate(root, version):
    if root.parent.name != 'profiles':
        raise LifecycleError('Plugin sync requires a named, managed Profile')
    target = Installation(root.parent.parent, Path(sys.executable), root.name, running_version=version)
    if target.home != root or target.profile()[0] != 'OK':
        raise LifecycleError('Plugin sync requires an existing managed Profile')
    row = _plugin_info(root, version)
    if row['state'] == 'newer':
        raise LifecycleError('Profile plugin is newer than this Dashboard package')
    states = inspect(target)
    if any(state == 'CONFLICT' for state, _ in states.values()):
        raise LifecycleError('Profile plugin or Hermes configuration has a conflict; left untouched')
    files: dict[str, str | None] = {name: sha256(raw).hexdigest() for name, raw in _plugin_files(target.plugin).items()}
    for name, path in (('receipt', child(target.plugin, PLUGIN_RECEIPT)), ('config', target.config)):
        raw = _bytes(path)
        files[name] = sha256(raw).hexdigest() if raw is not None else None
    shipped, _ = payload_plan(target.plugin)
    candidate = {name: sha256(raw).hexdigest() for name, raw in shipped.items()}
    revision = sha256(json.dumps([version, files, candidate], sort_keys=True).encode()).hexdigest()
    needs_install = row['state'] != 'installed' or any(state == 'MISSING' for state, _ in states.values())

    def install():
        if target.profile()[0] != 'OK' or lifecycle('install', target):
            raise LifecycleError('Plugin sync failed; check the local Profile before retrying')

    return row, revision, install if needs_install else None


def status(root, version):
    manager = AssetManager(root, package_version=version)
    rows = manager.status()
    try:
        plugin = _plugin_info(root, version)
    except (LifecycleError, OSError, ValueError, RuntimeError):
        plugin = dict(kind='plugin', name='evolis', state='conflict', installed=None, bundled=version)
    return [plugin, *rows]


def _table(rows):
    rendered = ''.join('<tr>' + ''.join(f'<td>{text(value)}</td>' for value in
                       (row['kind'], row['name'], row['installed'] or '—', row['bundled'] or '—',
                        _STATES[row['state']])) + '</tr>' for row in rows)
    return ('<table><thead><tr><th>类型</th><th>名称</th><th>已装版本</th><th>包内版本</th>'
            f'<th>状态</th></tr></thead><tbody>{rendered}</tbody></table>')


def workflow_update(scope, name):
    return scope + UPDATE + '?' + urlencode({'workflow': name})


def workflow_status(root, version):
    try:
        return status(root, version)
    except (LifecycleError, OSError, ValueError, RuntimeError):
        return None


def asset_detail(root, scope, rows, name, definition, cards):
    heading = '<section><h2>资产版本</h2>'
    if rows is None:
        return heading + '<p>资产清单不可用；请在本机检查 assets.json。</p></section>'
    kind = 'task' if cards else 'workflow'
    tasks = {node['uses'] for node in (definition or {}).get('tasks', [])}
    by_id = {(row['kind'], row['name']): row for row in rows}
    selected = by_id.get((kind, name))
    versions = [row for row in rows if row['kind'] == 'plugin']
    if name is not None:
        versions.append(selected or dict(kind=kind, name=name, installed=None, bundled=None, state='unmanaged'))
    versions += [by_id.get(('task', task), dict(kind='task', name=task, installed=None, bundled=None, state='unmanaged'))
                 for task in sorted(tasks)]
    body = heading + '<div class="table-scroll">' + _table(versions) + '</div>'
    if (not cards and selected and selected['bundled'] and is_managed(root)
            and selected['state'] in {'available', 'installed', 'missing', 'update available'}):
        label = '预览安装 Workflow' if selected['state'] == 'available' else '预览升级 Workflow 与 Task 依赖'
        body += '<p>' + link(workflow_update(scope, name), label) + '</p>'
    return body + '</section>'


def update_summary(views, version, *, writable):
    try:
        rows = status(views.queries.root, version)
        can_sync = writable and views.queries.root.parent.name == 'profiles' and is_managed(views.queries.root)
    except (LifecycleError, OSError, ValueError, RuntimeError):
        return '<section><h2>Profile 插件与内置资产</h2><p>资产清单不可用；请在本机检查 assets.json。</p></section>'
    body = '<section><h2>Profile 插件与内置资产</h2><p>包内版本来自当前 Dashboard 安装包，不是远端发布渠道。</p>'
    if can_sync:
        body += '<p>' + link(views.scope + UPDATE, '预览同步 Profile 插件与已安装资产') + '</p>'
    return body + '<div class="table-scroll">' + _table(rows) + '</div></section>'


def _config_path(root, workflow):
    return child(child(child(root, 'evolis'), 'workflow-configs'), workflow + '.json')


def _config_revision(root, workflow):
    path = _config_path(root, workflow)
    raw = _bytes(path)
    return sha256(str(path).encode() + (b'\0' if raw is None else b'\1' + raw)).hexdigest()


def configuration_snapshot(root, workflow):
    if workflow not in config.WORKFLOWS:
        raise QueryNotFound('Unknown Workflow')
    revision = _config_revision(root, workflow)
    override = config.load_override(root, workflow)
    if _config_revision(root, workflow) != revision:
        raise WorkflowConfigurationChanged
    return revision, override or {'schema': 'evolis.workflow-config/v1'}


class WorkflowConfigurationChanged(ValueError):
    """The saved override changed since editing began."""


def save_configuration(root, name, revision, encoded):
    from .dashboard_multica import _ConfigChanged, _configuration_write

    if name not in config.WORKFLOWS:
        raise QueryNotFound('Unknown Workflow')
    payload = json.loads(encoded, object_pairs_hook=_unique_keys)
    config.validate_override(payload, name)
    config_path = _config_path(root, name)
    lock = child(config_path.parent, config_path.stem + '.lock')
    if lock.exists() and not lock.is_file():
        raise LifecycleError('Configuration writer lock is not a regular file')
    try:
        with _configuration_write(config_path) as unchanged:
            if _config_revision(root, name) != revision:
                raise WorkflowConfigurationChanged
            unchanged()
            config.save_override(root, name, payload)
    except _ConfigChanged as exc:
        raise WorkflowConfigurationChanged from exc


def configuration(root, scope, workflow, token):
    if workflow not in config.WORKFLOWS:
        return ''
    try:
        revision = _config_revision(root, workflow)
        override = config.load_override(root, workflow)
    except (LifecycleError, OSError, ValueError, RuntimeError):
        # Do not render raw malformed files, exceptions, or arbitrary legacy data.
        return '<section><h2>Workflow 配置</h2><p role="alert">无法验证配置；请在本机检查 Workflow 配置及继承来源。</p></section>'
    # Project-specific selection is frozen at Run creation. Never serialize the
    # entire effective object (which may include private runtime/legacy fields).
    try:
        exposed, sources, warnings = _effective_view(config.load_effective(root, workflow), override)
    except (OSError, ValueError, RuntimeError):
        exposed, sources, warnings = {}, {}, ['无法解析当前继承值；请检查仓库与 Multica 集成配置。']
    source_summary = '<p>继承：Global → Project（创建 Run 时选择）→ Workflow 覆写 → Run 快照。</p>'
    encoded = json.dumps(override or {'schema': 'evolis.workflow-config/v1'}, ensure_ascii=False, indent=2)
    body = ('<section><h2>Workflow 配置</h2>' + source_summary
            + f'<p>保存到 <code>{text(str(_config_path(root, workflow)))}</code>。仅影响未来 Run；模板及历史不变。</p>'
            + f'<details open><summary>当前生效配置（未选择 Project）</summary><pre>{text(json.dumps(exposed, ensure_ascii=False, indent=2))}</pre></details>')
    if sources:
        body += f'<details><summary>配置来源</summary><pre>{text(json.dumps(sources, ensure_ascii=False, indent=2))}</pre></details>'
    for warning in warnings:
        body += f'<p role="status">{text(warning)}</p>'
    if token:
        target = scope + WORKFLOWS + '/' + workflow + '/configuration'
        body += ('<p>仅编辑用户覆写 JSON；认证通过集成配置的凭据引用管理，不要粘贴密钥。</p>'
                 + _form(target, token, 'save', '保存 Workflow 配置', revision=revision,
                         content='<label>Workflow 覆写 JSON <textarea name="payload" rows="14" cols="68" '
                         'required spellcheck="false">' + text(encoded) + '</textarea></label>')
                 + _form(target, token, 'probe', '检查已保存的 Multica 连接', revision=revision))
    return body + '</section>'


def _effective_view(effective, override):
    fields = {'connection', 'multica_connection', 'multica_cli_path', 'multica_server_url', 'multica_workspace_id',
              'repository', 'lean_dir', 'tex_entry', 'reviewer_id', 'require_remote_preview'}
    actual = effective.get('config', effective)
    result = {key: value for key, value in actual.items() if key in fields and type(value) in (str, bool)}
    landing_fields = {'landing_mode', 'merge_method', 'auto_ready_on_approve', 'multica_merge_agent_id',
                      'multica_cli_path', 'multica_server_url', 'multica_workspace_id', 'require_remote_preview'}
    landing = actual.get('landing', {})
    if isinstance(landing, dict):
        result['landing'] = {key: value for key, value in landing.items()
                             if key in landing_fields and type(value) in (str, bool)}
    roles = actual.get('roles', {})
    if isinstance(roles, dict):
        result['roles'] = {role: {key: value for key, value in binding.items()
                                  if key in ('agent_id', 'platform', 'label') and isinstance(value, str)}
                           for role, binding in roles.items() if isinstance(binding, dict)
                           and role in ('reviewer', 'lean', 'writer', 'pdf-builder', 'maintainer')}
    sources = {key: 'Workflow 覆写' if key in override else 'Global / 旧配置 / 默认值'
               for key in result if key not in ('landing', 'roles')}
    sources.update({f'landing.{key}': 'Workflow 覆写' if key in override else '策略默认值 / 仓库策略'
                    for key in result.get('landing', {})})
    sources.update({f'roles.{key}': 'Workflow 覆写' if key in override.get('roles', {}) else 'Global Multica 集成'
                    for key in result.get('roles', {})})
    mode = result.get('landing', {}).get('landing_mode', 'manual')
    warning = '维护者绑定并不证明其 GitHub 合并权限；落地前仍需权限预检。'
    warnings = [warning] if mode == 'multica' else []
    if mode == 'multica' and not result.get('roles', {}).get('maintainer'):
        warnings.append('Multica 落地缺少 maintainer 绑定。')
    if mode == 'direct':
        warnings.append('本机直合仍需有效的仓库权限和精确候选审批。')
    if mode == 'multica' and not all(result.get(key) for key in ('multica_connection', 'multica_workspace_id')):
        warnings.append('Multica 落地缺少已验证连接或工作区。')
    return result, sources, warnings


def _probe(root, workflow):
    from ...connectors.multica import multica_integration as multica
    from ...core.config import workflow_config

    route = workflow_config.load_effective(root, workflow)
    name = route.get('multica_connection')
    connection = multica._named(multica.load_config(root), name)
    cli = multica._effective_cli(connection.get('cli_path'))
    # A Workflow override is not authority to execute a new program or direct
    # Profile credentials to a different host. Probe only an existing route.
    if (route.get('multica_server_url') != connection['server_url']
            or route.get('multica_cli_path', cli) != cli):
        raise ValueError('Workflow route differs from the named integration')
    workspace = route.get('multica_workspace_id')
    return any(row['id'] == workspace for row in multica.list_workspaces(root, name)) if workspace else bool(
        multica.test_connection(root, name)['ok'])


def _preview_request(ctx, query):
    views, root, version, token, page = ctx.views, ctx.root, ctx.version, ctx.token, ctx.page
    fields = _parse(query.encode('ascii')) if query else {}
    if fields and (fields.keys() != {'workflow'} or not ASSET_ID.fullmatch(fields['workflow'])):
        raise ValueError('Invalid asset selection')
    name = fields.get('workflow')
    manager = AssetManager(root, package_version=version)
    rows, revision = manager.preview_upgrade(name)
    plugin_revision = ''
    if name is None:
        plugin_row, plugin_revision, install = _plugin_candidate(root, version)
        if install:
            rows.insert(0, dict(plugin_row, content_changed=True))
    else:
        ctx.set_back(name)
    if not rows:
        return page('没有需要更新的资产。')
    rows = [dict(row, state='update available' if row['installed'] else 'available') for row in rows]
    form = _form(views.scope + UPDATE, token, 'apply', '确认安装或更新', workflow=name or '',
                 revision=revision, plugin_revision=plugin_revision)
    return page('只更新此 Profile 的包内资产，不会重写 Workflow 配置、Run 或 Evidence。',
                extra='<div class="table-scroll">' + _table(rows) + '</div>' + form)


def _upgrade_request(ctx, action, fields):
    root, version, page = ctx.root, ctx.version, ctx.page
    if action != 'apply' or fields.keys() != {'workflow', 'revision', 'plugin_revision'}:
        raise ValueError('Invalid asset action')
    name = fields['workflow'] or None
    if name is not None and not ASSET_ID.fullmatch(name):
        raise ValueError('Invalid asset selection')
    plugin_plan: Callable | None = None
    if name is None:
        def resolve_plugin():
            _, revision, install = _plugin_candidate(root, version)
            return revision, install

        plugin_plan = resolve_plugin
    else:
        ctx.set_back(name)
    AssetManager(root, package_version=version).apply_upgrade(
        (fields['revision'], fields['plugin_revision'] or None), name, plugin=plugin_plan)
    return page('已更新 Profile 资产。请重启或新开 Hermes 会话以加载新版，现有 Run 快照不变。')


def _dispatch_asset_request(ctx, path, query, data, form_allowed):
    if data is None:
        if path != UPDATE:
            raise QueryNotFound('Page not found')
        return _preview_request(ctx, query)
    if not form_allowed:
        return HTTPStatus.FORBIDDEN, b'', None
    fields = _parse(data)
    submitted = fields.pop('token', '')
    if not submitted.isascii() or not compare_digest(submitted, ctx.token):
        return HTTPStatus.FORBIDDEN, b'', None
    action = fields.pop('action', '')
    if path == UPDATE:
        return _upgrade_request(ctx, action, fields)
    return _workflow_request(ctx, path, action, fields)


def _workflow_request(ctx, path, action, fields):
    config_route = CONFIG_ROUTE.fullmatch(path)
    if not config_route:
        raise QueryNotFound('Page not found')
    name = config_route[1]
    ctx.set_back(name)
    if (name not in ctx.views.queries.workflow_list()['workflows']
            and name not in AssetManager(ctx.root, package_version=ctx.version).catalog['workflow']):
        raise QueryNotFound('Unknown Workflow')
    if action == 'probe' and fields.keys() == {'revision'}:
        if _config_revision(ctx.root, name) != fields['revision']:
            raise WorkflowConfigurationChanged
        try:
            if _probe(ctx.root, name):
                return ctx.page('已验证 Multica 连接；未修改配置或权限。')
        except (MulticaReadFailure, ValueError, OSError):
            pass
        return ctx.page('未能验证已保存的 Multica 连接或工作区；请检查集成配置。', HTTPStatus.BAD_GATEWAY)
    if action != 'save' or fields.keys() != {'revision', 'payload'}:
        raise ValueError('Invalid configuration action')
    save_configuration(ctx.root, name, fields['revision'], fields['payload'])
    return HTTPStatus.SEE_OTHER, b'', ctx.views.scope + WORKFLOWS + '/' + name


def _asset_error(exc, page):
    if isinstance(exc, QueryNotFound):
        return HTTPStatus.NOT_FOUND, b'', None
    if isinstance(exc, (WorkflowLoadError, LifecycleError)):
        return page('操作被阻止：文件冲突、依赖不安全或预览已过时。请重新预览并检查本机资产。', HTTPStatus.CONFLICT)
    if isinstance(exc, WorkflowConfigurationChanged):
        return page('Workflow 配置已变化。请刷新后重试。', HTTPStatus.CONFLICT)
    if isinstance(exc, (ValueError, TypeError, RecursionError)):
        return page('未保存。请检查 JSON、允许的字段和值；不要提交凭据。', HTTPStatus.BAD_REQUEST)
    return page('操作未完成，请在本机检查 Profile。', HTTPStatus.INTERNAL_SERVER_ERROR)


def request(views, path, *, token, version, headers, origin, query, data):
    origins, fetch = headers.get_all('Origin', []), headers.get_all('Sec-Fetch-Site', [])
    if (origins and origins != [origin]) or fetch not in ([], ['same-origin'], ['none']):
        return HTTPStatus.FORBIDDEN, b'', None
    form_allowed = origins == [origin] and fetch != ['none']
    valid_content = headers.get_all('Content-Type') == ['application/x-www-form-urlencoded']
    if data is not None and form_allowed and (query or not valid_content):
        return HTTPStatus.BAD_REQUEST, b'', None
    change = path == UPDATE
    title = '资产更新预览' if change else 'Workflow 配置'
    switch = '/updates' if change else WORKFLOWS
    back = views.scope + switch

    def page(message, code=HTTPStatus.OK, extra=''):
        indicator = 'status' if code == HTTPStatus.OK else 'alert'
        body = f'<p role="{indicator}">{text(message)}</p>{extra}<p>{link(back, "返回")}</p>'
        return code, views._page(title, body, switch_to=switch), None

    def set_workflow_back(name):
        nonlocal back
        back = views.scope + WORKFLOWS + '/' + name

    ctx = SimpleNamespace(views=views, root=views.queries.root, version=version, token=token,
                          page=page, set_back=set_workflow_back)
    try:
        return _dispatch_asset_request(ctx, path, query, data, form_allowed)
    except (QueryNotFound, WorkflowLoadError, LifecycleError, ValueError, TypeError, OSError, RuntimeError) as exc:
        return _asset_error(exc, page)
