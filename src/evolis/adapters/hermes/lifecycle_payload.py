"""Discover and verify the files managed by the Hermes plugin installer."""

import ast
from hashlib import sha256
import json
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile

from . import lifecycle_legacy as legacy
from ...core.config.profile import PLUGIN_ID

PLUGIN_RECEIPT = ".evolis-version.json"
PAYLOAD = Path(__file__).resolve().parents[2] / "_plugin"


class LifecycleError(Exception):
    """Invalid or unsafe installation state."""


def child(parent: Path, name: str) -> Path:
    path = parent / name
    if path.is_symlink() or path.resolve() != path:
        raise LifecycleError(f"refusing redirected path: {path}")
    return path


def atomic_write(path: Path, data: bytes) -> None:
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else None
    with NamedTemporaryFile(dir=path.parent, prefix=".evolis-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.close()
            if mode is not None:
                temporary.chmod(mode)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


_HOST_ONLY = frozenset({
    'updates', 'asset_install', 'bootstrap', 'hermes_runtime', 'query', 'tui_control',
    'preview_serve',
})
_DEVICE = re.compile(r'con|prn|aux|nul|com[0-9]|lpt[0-9]')
_IDENTIFIER = re.compile(r'[a-z_][a-z0-9_]*')


def _identifier(part):
    return _IDENTIFIER.fullmatch(part) is not None and _DEVICE.fullmatch(part) is None


def _python_path(name):
    return name.endswith('.py') and all(_identifier(part) for part in name[:-3].split('/'))


def _host_only(top):
    return top in _HOST_ONLY or top.startswith(('cli', 'dashboard', 'lifecycle'))


def discover_payload(root: Path = PAYLOAD) -> tuple[str, ...]:
    """Return sorted installed names without importing plugin or host code.

    The contents of `_plugin` become the installed package root. Source
    dependencies and their package initializers are copied on demand; the
    host package initializer is not.
    Plugin sources may spell imports in either the installed layout or the
    source layout (one extra dot to reach siblings outside `_plugin`).
    """
    siblings = root.parent
    if root.is_symlink():
        raise LifecycleError(f'refusing redirected plugin root: {root}')
    roots = {}
    for path in sorted(root.rglob('*.py')):
        relative = path.relative_to(root)
        if any(part.startswith('.') or part == '__pycache__' for part in relative.parts):
            continue
        name = relative.as_posix()
        if not _python_path(name) or _host_only(relative.parts[0].removesuffix('.py')):
            raise LifecycleError(f'invalid or host-only plugin module: {name}')
        if path.is_symlink() or not path.is_file():
            raise LifecycleError(f'refusing redirected or non-file plugin source: {path}')
        roots[name] = path
    manifest = root / 'plugin.yaml'
    if '__init__.py' not in roots or not manifest.is_file() or manifest.is_symlink():
        raise LifecycleError(f'missing plugin entry or manifest: {root}')

    packages = {name.rsplit('/', 1)[0] for name in roots if '/' in name}
    packages |= {name[:pos] for name in packages for pos, char in enumerate(name) if char == '/'}
    if any(f'{package}.py' in roots for package in packages):
        raise LifecycleError('plugin package and module share an installed name')

    discovered = dict(roots)
    pending = list(roots)

    def include(parts, importer, *, required=True, source_layout=False):
        module = '/'.join(parts)
        if not parts:
            return True  # plugin root package
        top = parts[0]
        if _host_only(top):
            raise LifecycleError(f'host-only relative import {module} in {importer}')
        leaf = f'{module}.py'
        if not source_layout and (leaf in roots or module in packages):
            return True
        if top not in ('__init__', '_plugin') and all(map(_identifier, parts)):
            parent = siblings
            for part in parts[:-1]:
                parent = child(parent, part)
            path = child(parent, parts[-1] + '.py')
            package = child(child(parent, parts[-1]), '__init__.py')
            if path.is_file() or package.is_file():
                if any(map(_host_only, parts)):
                    raise LifecycleError(f'host-only relative import {module} in {importer}')
                if path.is_file() and package.is_file():
                    raise LifecycleError(f'plugin package and module share an installed name: {module}')

                def add(key, source):
                    stem = key.removesuffix('/__init__.py')
                    if key in roots or stem in packages or (stem != key and f'{stem}.py' in roots):
                        raise LifecycleError(f'plugin dependency shadows a plugin module: {key}')
                    if key not in discovered:
                        discovered[key] = source
                        pending.append(key)

                for depth in range(1, len(parts)):
                    key = '/'.join((*parts[:depth], '__init__.py'))
                    init = child(siblings.joinpath(*parts[:depth]), '__init__.py')
                    if not init.is_file():
                        raise LifecycleError(f'missing plugin dependency package initializer: {init}')
                    add(key, init)
                if path.is_file():
                    add(leaf, path)
                    if len(parts) > 1:
                        # Keep managing the old flat name when it forwards to
                        # this dependency (including upgrades and uninstall).
                        shim = child(siblings, path.name)
                        forwards = f'from .{".".join(parts[:-1])} import {parts[-1]} as _implementation'
                        if shim.is_file() and forwards in shim.read_text(encoding='utf-8').splitlines():
                            add(path.name, shim)
                else:
                    add(module + '/__init__.py', package)
                return True
        if required:
            raise LifecycleError(f'unresolved relative import {module} in {importer}')
        return False

    while pending:
        name = pending.pop()
        tree = ast.parse(discovered[name].read_bytes(), filename=str(discovered[name]))
        package = name.split('/')[:-1]
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or not node.level:
                continue
            upward = node.level - 1
            source_layout = name in roots and upward == len(package) + 1
            if upward > len(package) and not source_layout:
                raise LifecycleError(f'relative import leaves plugin package in {name}:{node.lineno}')
            base = package[:len(package) - upward] if not source_layout else []
            if node.module:
                base += node.module.split('.')
            include(base, name, source_layout=source_layout)
            for alias in node.names:
                if alias.name == '*':
                    continue
                # `from . import x` at the plugin root declares a module;
                # in a subpackage, x may instead be an exported attribute.
                include([*base, alias.name], name, required=not node.module and not base,
                        source_layout=source_layout)
    return tuple(sorted((*discovered, 'plugin.yaml')))


FILES = discover_payload()


def payload_bytes(name):
    if name not in FILES:
        raise LifecycleError(f'not a managed plugin file: {name}')
    path = PAYLOAD / name
    return (path if path.is_file() else PAYLOAD.parent / name).read_bytes()


def plugin_file(plugin, name):
    """Resolve every component, rejecting redirected or non-directory parents."""
    *parents, leaf = name.split('/')
    for part in parents:
        plugin = child(plugin, part)
        if plugin.exists() and not plugin.is_dir():
            raise LifecycleError(f'not a plugin directory: {plugin}')
    return child(plugin, leaf)


def payload_state(name: str, installed: bytes, current: bytes, receipt=None) -> str:
    # Recognize the current build across checkout styles without accepting mixed
    # EOL, bare CR, or any edits. Never normalize an unknown legacy file to hash it.
    lf, crlf = sorted((installed, current), key=len)
    if installed == current or (b"\r" not in lf and lf.replace(b"\n", b"\r\n") == crlf):
        return "current"
    if receipt is not None:
        lf = _uniform_lf(installed)
        if lf is not None and sha256(lf).hexdigest() == receipt['files'].get(name):
            return "legacy"
        return "foreign"
    digest = sha256(installed).hexdigest()
    return "legacy" if legacy.is_legacy_payload(name, digest) else "foreign"


def _uniform_lf(data: bytes) -> bytes | None:
    # Treat a uniform LF/CRLF conversion as equivalent, not mixed EOL or edits.
    if b'\r' not in data:
        return data
    lf = data.replace(b'\r\n', b'\n')
    if b'\r' not in lf and data == lf.replace(b'\n', b'\r\n'):
        return lf
    return None


def _text_digest(data: bytes) -> str:
    lf = _uniform_lf(data)
    return sha256(data if lf is None else lf).hexdigest()


def _version(value):
    try:
        from packaging.version import InvalidVersion, Version
    except ModuleNotFoundError:
        return None  # A source checkout may not have the advisory dependency yet.

    try:
        return Version(value) if isinstance(value, str) else None
    except InvalidVersion:
        return None


def _plugin_files(plugin):
    result = {}
    for name in FILES:
        path = plugin_file(plugin, name)
        if path.is_file():
            result[name] = path.read_bytes()
        elif path.exists():
            raise LifecycleError(f'modified or foreign plugin file: {path}')
    return result


def _receipt_filename(name):
    # Older versions may list retired modules, including nested modules.
    # Only current FILES are managed. Reject traversal and nonportable names.
    return name == "plugin.yaml" or _python_path(name)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key')
        result[key] = value
    return result


def _plugin_receipt(path):
    try:
        try:
            mode = path.stat().st_mode
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(mode):
            raise LifecycleError(f'not a regular Evolis plugin version receipt: {path}')
        record = json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=_unique_object)
    except (OSError, ValueError, RecursionError) as exc:
        raise LifecycleError(f'could not read Evolis plugin version receipt: {path}') from exc
    if (not isinstance(record, dict) or record.keys() != {'schema', 'version', 'files'}
            or record['schema'] != 'evolis.plugin-version/v1' or _version(record['version']) is None
            or not isinstance(record['files'], dict) or not {'plugin.yaml', '__init__.py'} <= record['files'].keys()
            or not all(_receipt_filename(name) and isinstance(digest, str) and re.fullmatch(r'[0-9a-f]{64}', digest)
                       for name, digest in record['files'].items())):
        raise LifecycleError(f'unrecognized Evolis plugin version receipt: {path}')
    return record


def _payload_states(installed, shipped, receipt):
    return {name: payload_state(name, installed[name], data, receipt) if name in installed else 'missing'
            for name, data in shipped.items()}


def payload_plan(plugin):
    if plugin.exists() and not plugin.is_dir():
        raise LifecycleError(f'not a plugin directory: {plugin}')
    receipt = _plugin_receipt(child(plugin, PLUGIN_RECEIPT))
    shipped = {name: payload_bytes(name) for name in FILES}
    states = _payload_states(_plugin_files(plugin), shipped, receipt)
    for name, state in states.items():
        if state == 'foreign':
            raise LifecycleError(f'modified or foreign plugin file: {plugin / name}')
    return shipped, states

def copy_payload(plugin) -> None:
    shipped, states = payload_plan(plugin)
    plugin.mkdir(parents=True, exist_ok=True)
    # Install the entry point last, as in the original static list.
    for name in sorted(states, key=lambda name: (name == '__init__.py', name)):
        state = states[name]
        if state == 'current':
            continue
        path = plugin_file(plugin, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        data = shipped[name]
        if state == 'missing':
            with path.open("xb") as stream:
                stream.write(data)
        else:
            atomic_write(path, data)

def remove_payload(plugin) -> None:
    payload_plan(plugin)
    for name in FILES:
        plugin_file(plugin, name).unlink(missing_ok=True)
    child(plugin, PLUGIN_RECEIPT).unlink(missing_ok=True)
    # Never remove a whole directory: user additions and caches are not ours.

def _write_plugin_receipt(plugin, installed_version):
    if _version(installed_version) is None:
        raise LifecycleError('cannot write Evolis plugin version receipt: package version is unknown or invalid')
    path = child(plugin, PLUGIN_RECEIPT)
    previous = _plugin_receipt(path)
    # Record package bytes, not arbitrary on-disk content. Uniform EOL
    # conversions have the same digest as the package bytes.
    record = {'schema': 'evolis.plugin-version/v1', 'version': installed_version,
              'files': {name: _text_digest(payload_bytes(name)) for name in FILES}}
    try:
        if previous != record:
            atomic_write(path, (json.dumps(record, sort_keys=True) + '\n').encode('utf-8'))
    except OSError as exc:
        raise LifecycleError(f'could not write Evolis plugin version receipt: {path}: {exc}') from exc


def _older_plugin(home, current):
    plugin = child(child(home, 'plugins'), PLUGIN_ID)
    record = _plugin_receipt(child(plugin, PLUGIN_RECEIPT))
    installed = _plugin_files(plugin)
    if not {'plugin.yaml', '__init__.py'} <= installed.keys():
        return None
    shipped = {name: payload_bytes(name) for name in FILES}
    states = set(_payload_states(installed, shipped, record).values())
    if 'legacy' not in states or 'foreign' in states:
        return None
    if record is not None:
        previous = _version(record['version'])
        return str(previous) if previous < current else None

    # Pre-receipt releases all used plugin.yaml version 0.1.0. Identify these
    # release-era payloads by the exact shipped entry, never by the YAML version.
    entry = sha256(installed['__init__.py']).hexdigest()
    for release, digests in (('0.2.4', legacy.PREVIEW_024_PAYLOAD['__init__.py']),
                             ('0.2.5', legacy.PROMOTION_PARENT_PAYLOAD['__init__.py'][2:]),
                             ('0.2.6', legacy.PREVIEW_026_TRAJECTORY_PAYLOAD['__init__.py']),
                             ('0.2.7', legacy.PREVIEW_027_INTAKE_PAYLOAD['__init__.py'])):
        if entry in digests and _version(release) < current:
            return release + '-era payload'
    return None
