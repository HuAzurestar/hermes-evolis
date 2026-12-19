"""Manage opt-in bundled YAML in the selected Evolis Profile, not its Runs."""
from contextlib import suppress
from hashlib import sha256
from importlib.metadata import version
from importlib.resources import files
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from ...adapters.hermes.await_tool import TOOL as AWAIT_TOOL, AwaitTool
from ...adapters.hermes.external_await import MATH_ROLE_AWAIT
from ...connectors.github.github_delivery import REVIEW_AWAIT
from ..checkout import BUILTIN_ACCEPTANCE
from ..profile_files import LifecycleError, atomic_write, child
# POLA-247: deprecated reverse bindings; only host installation and version parsing remain.
from ...adapters.hermes.lifecycle import lifecycle
from ...adapters.hermes.lifecycle_payload import _version
from ..run_store import _writer_lock
from ..task_tools import TASK_TOOL_REGISTRY, preflight_task_tool
from ..workflow import CapabilityRegistry, load_workflow, read_workflow_definition


MANIFEST = 'assets.json'
SCHEMA = 'evolis.assets/v1'
KINDS = ('workflow', 'task')
ASSET_ID = re.compile(r'[a-z][a-z0-9-]*\Z')
def _external_shape(*_args, **_kwargs):
    raise RuntimeError('Asset validation never executes external Await.')


CAPABILITIES = CapabilityRegistry({**TASK_TOOL_REGISTRY, AWAIT_TOOL: AwaitTool.call, REVIEW_AWAIT: _external_shape,
                                   MATH_ROLE_AWAIT: _external_shape}, BUILTIN_ACCEPTANCE, preflight_task_tool)


def _check_id(name):
    if not isinstance(name, str) or not ASSET_ID.fullmatch(name):
        raise LifecycleError(f'invalid built-in asset ID: {name!r}')


def _catalog():
    root = files('evolis.assets')
    return {kind: {p.name[:-5]: p.read_bytes() for p in root.joinpath(kind + 's').iterdir()
                   if p.name.endswith('.yaml') and p.is_file()} for kind in KINDS}


def _bytes(path):
    if not path.exists():
        return None
    if not path.is_file():
        raise LifecycleError(f'not a regular asset file: {path}')
    return path.read_bytes()


def _digest(data):
    return sha256(data).hexdigest()


def _decode(data):
    if data is None:
        return {'schema': SCHEMA, 'workflow': {}, 'task': {}}
    try:
        record = json.loads(data)
        if record.keys() != {'schema', *KINDS} or record['schema'] != SCHEMA:
            raise ValueError('schema')
        for kind in KINDS:
            for name, entry in record[kind].items():
                _check_id(name)
                if (entry.keys() != {'version', 'sha256', 'customized'} or
                        not isinstance(entry['version'], str) or not entry['version'] or
                        not re.fullmatch('[a-f0-9]{64}', entry['sha256']) or type(entry['customized']) is not bool):
                    raise ValueError('entry')
    except (AttributeError, TypeError, ValueError, RecursionError) as exc:
        raise LifecycleError('unrecognized Evolis asset manifest; left untouched') from exc
    return record


def _definition(name, workflow, tasks, *, paper_landing=None):
    """Use the runtime loader with only the Task routes supported by the shipped plugin."""
    with TemporaryDirectory(prefix='evolis-assets-') as tmp:
        root = Path(tmp)
        for kind, entries in (('workflow', {name: workflow}), ('task', tasks)):
            (root / kind).mkdir()
            for key, data in entries.items():
                _check_id(key)
                (root / kind / (key + '.yaml')).write_bytes(data)
        return load_workflow(root, name, CAPABILITIES, paper_landing=paper_landing)


def _references(definition):
    return {node.uses for node in definition.tasks} | ({'math-paper-landing'} if definition.id == 'math-paper' else set())


class AssetManager:
    def __init__(self, profile, catalog=None, package_version=None):
        self.profile = profile
        self.data = child(profile, 'evolis')
        self.manifest = child(self.data, MANIFEST)
        self.catalog = _catalog() if catalog is None else catalog
        self.version = version('hermes-evolis') if package_version is None else package_version

    def _path(self, kind, name):
        _check_id(name)
        folder = child(self.profile, kind)
        if folder.is_dir():
            filename = name + '.yaml'
            for path in folder.iterdir():
                if path.name.casefold() == filename.casefold() and path.name != filename:
                    raise LifecycleError(f'asset name differs only in case: {path}')
        return child(folder, name + '.yaml')

    def _bundle(self, name, *, paper_landing=None):
        _check_id(name)
        if name not in self.catalog['workflow']:
            raise LifecycleError(f'unknown bundled workflow: {name}')
        return _definition(name, self.catalog['workflow'][name], self.catalog['task'], paper_landing=paper_landing)

    def _state(self, kind, name, entry):
        old = _bytes(self._path(kind, name))
        if old is None:
            return 'missing' if entry else 'available'
        if entry is None:
            return 'conflict'
        if _digest(old) != entry['sha256']:
            return 'modified'
        if entry['customized']:
            return 'customized'
        candidate = self.catalog[kind].get(name)
        if candidate is None:
            return 'installed'
        previous, current = _version(entry['version']), _version(self.version)
        if previous is not None and current is not None and previous > current:
            return 'newer'
        return 'installed' if entry['version'] == self.version and old == candidate else 'update available'

    def list(self):
        for row in self.status():
            print(f'{row["kind"]} {row["name"]}: {row["state"]} '
                  f'(installed {row["installed"] or "-"}; bundled {row["bundled"] or "-"})')

    def status(self):
        """Machine-readable equivalent of --list-assets; never repairs the Profile."""
        record = _decode(_bytes(self.manifest))
        rows = []
        for kind in KINDS:
            for name in sorted(self.catalog[kind].keys() | record[kind].keys()):
                entry = record[kind].get(name)
                try:
                    state = self._state(kind, name, entry)
                except (OSError, LifecycleError):
                    state = 'conflict'
                rows.append(dict(kind=kind, name=name, state=state,
                                 installed=entry['version'] if entry else None,
                                 bundled=self.version if name in self.catalog[kind] else None))
        return rows

    def preview(self, name):
        definition = self._bundle(name)
        record = _decode(_bytes(self.manifest))
        header = self._state('workflow', name, record['workflow'].get(name))
        print(f'workflow {name} (bundled {self.version}; {header}; workspace: {definition.workspace or "none"})')
        for node in definition.tasks:
            state = self._state('task', node.uses, record['task'].get(node.uses))
            print(f'  {node.id}: {node.task.title} [{node.uses}: {state}]')
            print(f'    depends on: {", ".join(node.rely) or "none"}; tools: {", ".join(node.task.tools) or "none"}')
            print('    ' + node.task.guide.strip().replace('\n', '\n    '))

    def _users(self, excluding):
        """Include manually installed workflows and fail closed if one cannot be read."""
        directory = child(self.profile, 'workflow')
        if not directory.exists():
            return set()
        result = set()
        for path in sorted(directory.iterdir()):
            if path.suffix != '.yaml' or path.stem in excluding:
                continue
            child(directory, path.name)
            result.update(_references(read_workflow_definition(self.profile, path.stem)))
        return result

    def _write_plan(self, name, record, mode, *, updating=None):
        definition = self._bundle(name, paper_landing=(name == 'math-paper'))
        desired = [('task', dep) for dep in sorted(_references(definition))] + [('workflow', name)]
        if mode == 'upgrade' and name not in record['workflow']:
            raise LifecycleError(f'workflow {name} is not installed; use --add-asset')
        operations = []
        for kind, key in desired:
            path = self._path(kind, key)
            old, new = _bytes(path), self.catalog[kind][key]
            entry = record[kind].get(key)
            if (old is not None and (entry is None or _digest(old) != entry['sha256']) or
                    entry and entry['customized']):
                raise LifecycleError(f'asset conflict: {path}; existing file left untouched')
            if mode == 'add' and old is not None and old != new:
                raise LifecycleError(f'asset update required: {path}; use --upgrade-asset')
            # A content-changing upgrade cannot silently change another workflow's dependency.
            if kind == 'task' and old is not None and old != new and key in self._users(updating or {name}):
                raise LifecycleError(f'Task {key} is shared with another workflow; left untouched')
            operations.append((path, old, new))
            record[kind][key] = {'version': self.version, 'sha256': _digest(new), 'customized': False}
        return operations

    def _owned_workflow(self, name, record):
        workflow = self._path('workflow', name)
        entry = record['workflow'].get(name)
        old = _bytes(workflow)
        if entry is None or old is None or _digest(old) != entry['sha256']:
            raise LifecycleError(f'workflow {name} is missing, unmanaged or locally modified; left untouched')
        definition = read_workflow_definition(self.profile, name)
        return workflow, old, entry, _references(definition)

    def _configure_plan(self, name, record, source):
        path, old, entry, deps = self._owned_workflow(name, record)
        data = source.read_bytes()
        tasks = {dep: _bytes(self._path('task', dep)) for dep in deps}
        if any(raw is None for raw in tasks.values()):
            raise LifecycleError('existing Task dependency is missing')
        definition = _definition(name, data, tasks, paper_landing=(name == 'math-paper'))
        if _references(definition) != deps:
            raise LifecycleError('configuration must preserve the workflow Task dependencies')
        entry.update(sha256=_digest(data), customized=True)
        return [(path, old, data)]

    def _remove_plan(self, name, record):
        path, old, _, deps = self._owned_workflow(name, record)
        users = self._users({name})
        operations = [(path, old, None)]
        del record['workflow'][name]
        for dep in sorted(deps - users):
            entry = record['task'].get(dep)
            if entry is None or entry['customized']:
                continue
            task = self._path('task', dep)
            old = _bytes(task)
            if old is not None and _digest(old) == entry['sha256']:
                operations.append((task, old, None))
                del record['task'][dep]
        return operations

    @staticmethod
    def _apply(path, expected, new):
        child(path.parent, path.name)
        if _bytes(path) != expected:
            raise LifecycleError(f'asset changed while applying the plan: {path}')
        if new == expected:
            return False
        if new is None:
            path.unlink()
        elif expected is None:
            with path.open('xb') as stream:
                stream.write(new)
        else:
            atomic_write(path, new)
        return True

    def _lock(self):
        lock = child(self.data, 'assets.lock')
        if lock.exists() and not lock.is_file():
            raise LifecycleError('Asset writer lock is not a regular file')
        self.data.mkdir(exist_ok=True)
        return _writer_lock(lock)

    def mutate(self, mode, name, source=None):
        _check_id(name)
        with self._lock():
            original = _bytes(self.manifest)
            record = _decode(original)
            if mode == 'remove':
                if name not in record['workflow'] and _bytes(self._path('workflow', name)) is None:
                    return  # Repeated removal does not change anything.
                plan = self._remove_plan(name, record)
            elif mode == 'configure':
                plan = self._configure_plan(name, record, source)
            else:
                plan = self._write_plan(name, record, mode)
            self._commit(original, record, plan)

    def _commit(self, original, record, plan):
        manifest = (json.dumps(record, sort_keys=True, indent=2) + '\n').encode('utf-8')
        applied = []
        try:
            for path, expected, new in plan:
                if new is not None:
                    path.parent.mkdir(exist_ok=True)
                if self._apply(path, expected, new):
                    applied.append((path, new, expected))
            if record != _decode(original):
                if _bytes(self.manifest) != original:
                    raise LifecycleError('asset manifest changed while applying the plan')
                atomic_write(self.manifest, manifest)
        except (OSError, LifecycleError):
            for path, expected, previous in reversed(applied):
                with suppress(OSError, LifecycleError):
                    self._apply(path, expected, previous)
            raise

    def _upgrade_plan(self, name):
        from ..config.profile import is_managed

        if not is_managed(self.profile):
            raise LifecycleError('asset changes require an existing, managed Evolis Profile')
        original = _bytes(self.manifest)
        record = _decode(original)
        if name is None:
            # Synchronize only workflows already opted in and still shipped. A
            # customized workflow is not an upgrade target; its dependencies
            # still constrain other upgrades exactly like local workflows do.
            names = {key for key in record['workflow'].keys() & self.catalog['workflow'].keys()
                     if not record['workflow'][key]['customized']}
        else:
            names = {name}
        operations = {}
        for key in sorted(names):
            mode = 'add' if key not in record['workflow'] else 'upgrade'
            for op in self._write_plan(key, _decode(original), mode, updating=names):
                operations[op[0]] = op
        plan = list(operations.values())
        changes = []
        basis = []
        for path, old, new in plan:
            kind, key = path.parent.name, path.stem
            entry = record[kind].get(key)
            previous = _version(entry['version']) if entry else None
            current = _version(self.version)
            if previous is not None and current is not None and previous > current:
                raise LifecycleError(f'{kind} {key} was installed from a newer package; left untouched')
            candidate = {'version': self.version, 'sha256': _digest(new), 'customized': False}
            if old != new or entry != candidate:
                changes.append(dict(kind=kind, name=key, installed=entry['version'] if entry else None,
                                    bundled=self.version, content_changed=old != new))
            record[kind][key] = candidate
            basis.append((kind, key, _digest(old) if old is not None else None, candidate['sha256']))
        revision = _digest(json.dumps([str(self.profile), name, self.version,
                                      _digest(original) if original is not None else None, basis]).encode())
        return original, record, plan, changes, revision

    def preview_upgrade(self, name=None):
        """Preview a single upgrade or a Profile sync without writing anything."""
        _, _, _, changes, revision = self._upgrade_plan(name)
        return changes, revision

    def apply_upgrade(self, revision, name=None, *, plugin=None):
        """Recompute a confirmed plan under the same writer lock as the CLI."""
        self._upgrade_plan(name)  # Refuse before creating a directory/lock if not viable.
        with self._lock():
            original, record, plan, changes, current = self._upgrade_plan(name)
            plugin_revision, update_plugin = plugin() if plugin else (None, None)
            if (current, plugin_revision) != revision:
                raise LifecycleError('asset plan changed; preview it again')
            if update_plugin is not None:
                update_plugin()
            if changes:
                self._commit(original, record, plan)


def asset_command(target, action, name=None, source=None):
    status, detail = target.profile()
    if status == 'CONFLICT':
        raise LifecycleError(detail)
    assets = AssetManager(target.home)
    if action == 'list':
        assets.list()
    elif action == 'preview':
        assets.preview(name)
    else:
        if action in ('add', 'upgrade'):
            # Reject invalid assets and collisions ahead of any Profile repair.
            assets._write_plan(name, _decode(_bytes(assets.manifest)), action)
            if lifecycle('install', target):
                return 1
        elif status != 'OK':
            raise LifecycleError('asset changes require an existing, managed Evolis Profile')
        assets.mutate(action, name, source)
        print(f'{action}: {name} ({target.name})')
    return 0
