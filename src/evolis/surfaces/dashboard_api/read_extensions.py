"""Inventory profile declarations without loading extension code or exporting authored content."""

import stat
from collections import Counter
from pathlib import Path

from ruamel.yaml import YAML, YAMLError

from evolis.contracts.dashboard_extensions import ExtensionInventory
from evolis.core.task_tools import TASK_TOOL_REGISTRY

from .access import APIError
from .read_common import safe_identifier

__all__ = ['get_extensions']

_MAX_CONFIG = 512 * 1024
_MAX_SKILL_HEADER = 4000
_MAX_ENTRIES = 10000
_SKIP_DIRS = {'profiles', '__pycache__', 'node_modules', 'site-packages', 'venv'}
_SKILL_SUPPORT_DIRS = {'scripts', 'references', 'templates', 'assets'}


def _map(value):
    return value if isinstance(value, dict) else {}


def _list(value):
    return value if isinstance(value, list) else []


def _names(value):
    return {item for item in _list(value) if isinstance(item, str)}


def _node(path):
    try:
        if path.resolve() == path and not path.is_symlink():
            return path.lstat()
    except (FileNotFoundError, RuntimeError):
        pass
    return None


def _file(path):
    info = _node(path)
    return info if info and stat.S_ISREG(info.st_mode) and info.st_nlink == 1 else None


def _read(path, limit):
    with path.open('rb') as stream:
        return stream.read(limit)


def _parse(data):
    parser = YAML(typ='safe', pure=True)
    return parser.load(data)


def _yaml(path):
    if _file(path) is None:
        if path.exists() or path.is_symlink():
            raise ValueError('Expected an unaliased regular file')
        return {}
    data = _read(path, _MAX_CONFIG + 1)
    if len(data) > _MAX_CONFIG:
        raise ValueError('Profile metadata too large')
    parsed = _parse(data)
    if parsed is not None and not isinstance(parsed, dict):
        raise ValueError('Expected a mapping')
    return _map(parsed)


def _optional_yaml(path):
    try:
        return _yaml(path)
    except (OSError, ValueError, RecursionError, YAMLError):
        return {}


def _dirs(path):
    info = _node(path)
    if info and stat.S_ISDIR(info.st_mode):
        for child in path.iterdir():
            if not child.name.startswith('.') and child.name.casefold() not in _SKIP_DIRS:
                note = child.lstat()
                if stat.S_ISDIR(note.st_mode):
                    yield child


def _prompt(root, cfg):
    soul = root / 'SOUL.md'
    identity = 'builtin_fallback'
    try:
        info = _file(soul)
        if info is None:
            if soul.exists() or soul.is_symlink():
                identity = 'unavailable'
        elif info.st_size > _MAX_CONFIG:
            identity = 'unavailable'
        elif _read(soul, _MAX_CONFIG).decode('utf-8-sig').strip():
            identity = 'profile_soul'
    except (OSError, UnicodeError):
        identity = 'unavailable'
    prompt = _map(cfg.get('agent')).get('system_prompt')
    personality = _map(cfg.get('display')).get('personality')
    return {'identity': identity, 'system_prompt_configured': isinstance(prompt, str) and bool(prompt.strip()),
            'personality_selected': isinstance(personality, str) and bool(personality.strip())}


def _skill_name(path):
    metadata = {}
    try:
        lines = _read(path, _MAX_SKILL_HEADER).decode('utf-8-sig', errors='ignore').splitlines()
        if lines and lines[0] == '---' and '---' in lines[1:]:
            metadata = _map(_parse('\n'.join(lines[1:lines.index('---', 1)])))
    except (ValueError, RecursionError, YAMLError):
        return None
    return safe_identifier(metadata.get('name', path.parent.name))


def _skill_candidates(root):
    stack = [root]
    visited = 0
    while stack:
        path = stack.pop()
        skill = path / 'SKILL.md'
        has_skill = _file(skill) is not None
        for child in _dirs(path):
            if has_skill and child.name in _SKILL_SUPPORT_DIRS:
                continue
            stack.append(child)
            visited += 1
            if visited > _MAX_ENTRIES:
                raise ValueError('Too many profile skill directories')
        if has_skill and (name := _skill_name(skill)) is not None:
            yield name


def _local_skill_dir(root, value):
    if not isinstance(value, str) or not value.strip() or any(c in value for c in ('~', '$', '\\', '\0')):
        return None
    path = root / value.strip()
    if path == root or not path.is_relative_to(root) or '..' in path.parts:
        return None
    if path.relative_to(root).parts[0].casefold() == 'profiles' or path.resolve() != path:
        return None
    return path


def _skills(root, cfg):
    skill_cfg = _map(cfg.get('skills'))
    external = skill_cfg.get('external_dirs')
    external = [external] if isinstance(external, str) else _list(external)
    sections = [('profile', [root / 'skills']), ('create_dir', [skill_cfg.get('create_dir')]),
                ('external_dir', external)]
    disabled = _names(skill_cfg.get('disabled')) - {'hermes-agent'}
    used_paths = set()
    seen = set()
    inventory = []
    omitted = False
    for source, roots in sections:
        candidates = Counter()
        for raw in roots:
            if raw is None:
                continue
            path = _local_skill_dir(root, str(raw) if isinstance(raw, Path) else raw)
            if path is None:
                omitted = True
            elif path not in used_paths:
                used_paths.add(path)
                candidates.update(_skill_candidates(path))
        inventory.extend({'name': name, 'source': source} for name, count in candidates.items()
                         if count == 1 and name not in seen and name not in disabled)
        seen.update(candidates)
    return sorted(inventory, key=lambda row: row['name']), omitted


def _plugin_manifests(root):
    for folder in _dirs(root / 'plugins'):
        direct = _optional_yaml(folder / 'plugin.yaml') or _optional_yaml(folder / 'plugin.yml')
        if direct:
            yield folder.name, direct
            continue
        for child in _dirs(folder):
            manifest = _optional_yaml(child / 'plugin.yaml') or _optional_yaml(child / 'plugin.yml')
            if manifest:
                yield folder.name + '/' + child.name, manifest


def _plugins(root, cfg):
    cfg = _map(cfg.get('plugins'))
    enabled, disabled = _names(cfg.get('enabled')), _names(cfg.get('disabled'))
    for key, manifest in _plugin_manifests(root):
        name = safe_identifier(manifest.get('name'))
        if name is not None and enabled & {key, name} and not disabled & {key, name}:
            yield name, manifest


def _mcp(cfg):
    for raw, value in _map(cfg.get('mcp_servers')).items():
        if (name := safe_identifier(raw)) is None or not isinstance(value, dict):
            continue
        transport = 'http' if value.get('url') else 'stdio' if value.get('command') else 'unspecified'
        yield {'name': name, 'transport': transport, 'enabled': value.get('enabled', True) is True}


def _gateway_hooks(root):
    for folder in _dirs(root / 'hooks'):
        events = _names(_optional_yaml(folder / 'HOOK.yaml').get('events'))
        if events and _file(folder / 'handler.py') and (name := safe_identifier(folder.name)):
            yield {'source': 'gateway', 'name': name, 'event_count': len(events)}


def _configured_hooks(cfg):
    for event, rows in _map(cfg.get('hooks')).items():
        count = sum(isinstance(row, dict) for row in _list(rows))
        if not count or (name := safe_identifier(event)) is None:
            continue
        yield {'source': 'outbound' if event == 'outbound' else 'shell', 'name': name, 'event_count': count}


def _inventory(root, cfg):
    skills, omitted = _skills(root, cfg)
    tools = set()
    hooks = [*_gateway_hooks(root), *_configured_hooks(cfg)]
    for plugin, manifest in _plugins(root, cfg):
        tools.update((plugin, name) for name in _names(manifest.get('provides_tools')) if safe_identifier(name))
        events = _names(manifest.get('provides_hooks', manifest.get('hooks')))
        if events:
            hooks.append({'source': 'plugin', 'name': plugin, 'event_count': len(events)})
    return ExtensionInventory.model_validate({
        'scope': 'profile_local', 'prompt': _prompt(root, cfg), 'skills': skills, 'uninspected_skill_sources': omitted,
        'builtin_task_tools': sorted(TASK_TOOL_REGISTRY),
        'custom_tools': [{'plugin': plugin, 'name': name} for plugin, name in sorted(tools)],
        'mcp_servers': sorted(_mcp(cfg), key=lambda row: row['name']),
        'hooks': sorted(hooks, key=lambda row: (row['source'], row['name'])),
    })


def get_extensions(views, _dashboard, _params) -> ExtensionInventory:
    if not views.integrations_enabled:
        raise APIError(403)
    root = views.queries.root
    try:
        return _inventory(root, _yaml(root / 'config.yaml'))
    except (OSError, ValueError, RuntimeError, YAMLError) as exc:
        raise APIError(503) from exc
