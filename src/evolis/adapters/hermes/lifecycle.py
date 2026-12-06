"""Install, inspect and unregister the components of the dedicated Evolis profile."""

from ast import literal_eval
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import Callable

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from evolis.core.config.environment import environment_value, generic_child_env
from ...core.config.profile import DEFAULT_PROFILE, OWNER, OWNER_FILE, PLUGIN_ID, is_managed, validate_managed_name

from .lifecycle_legacy import (
    POLA104_PARENT_PAYLOAD as POLA104_PARENT_PAYLOAD,
    PROMOTE_0211_PAYLOAD as PROMOTE_0211_PAYLOAD,
    POLA_102_BASE_PAYLOAD as POLA_102_BASE_PAYLOAD,
    LEGACY_PAYLOAD as LEGACY_PAYLOAD,
    RELEASE_CRLF as RELEASE_CRLF,
    DRAFT41_PAYLOAD as DRAFT41_PAYLOAD,
    PREVIEW_024_PAYLOAD as PREVIEW_024_PAYLOAD,
    POLA94_PREVIEW_PAYLOAD as POLA94_PREVIEW_PAYLOAD,
    PROMOTION_PARENT_PAYLOAD as PROMOTION_PARENT_PAYLOAD,
    PREVIEW_026_TRAJECTORY_PAYLOAD as PREVIEW_026_TRAJECTORY_PAYLOAD,
    PREVIEW_027_INTAKE_PAYLOAD as PREVIEW_027_INTAKE_PAYLOAD,
    MATH_PAPER_PARENT_PAYLOAD as MATH_PAPER_PARENT_PAYLOAD,
    POLA96_PROMOTION_PAYLOAD as POLA96_PROMOTION_PAYLOAD,
    POLA99_UPGRADE_PAYLOAD as POLA99_UPGRADE_PAYLOAD,
    POLA104_UPGRADE_PAYLOAD as POLA104_UPGRADE_PAYLOAD,
    POLA99_PROMOTION_PARENT_PAYLOAD as POLA99_PROMOTION_PARENT_PAYLOAD,
    POLA_100_BASE_PAYLOAD as POLA_100_BASE_PAYLOAD,
)
from .lifecycle_payload import (
    FILES, PAYLOAD as PAYLOAD, PLUGIN_RECEIPT, LifecycleError, atomic_write, child,
    payload_bytes as payload_bytes, payload_state as payload_state,
    _older_plugin, _text_digest, _version, _write_plugin_receipt, copy_payload, payload_plan, remove_payload,
)

PERMISSION = "allow_gateway_injection"
DATA = ("workflow", "evolis", "evolis/runs", "evolis/evidence")


def _older_workflows(home, current):
    asset_dir = child(home, 'evolis')
    if not asset_dir.is_dir():
        return []
    from ...core.assets.asset_install import MANIFEST, _bytes, _catalog, _decode, _references
    from ...core.workflow import WorkflowLoadError, read_workflow_definition

    manifest = _bytes(child(asset_dir, MANIFEST))
    if manifest is None:
        return []
    record, catalog = _decode(manifest), _catalog()

    def stale(kind, name):
        entry, shipped = record[kind].get(name), catalog[kind].get(name)
        if entry is None or shipped is None or entry['customized']:
            return None
        previous = _version(entry['version'])
        if previous is None or previous >= current:
            return None
        installed = _bytes(child(child(home, kind), name + '.yaml'))
        if (installed is not None and sha256(installed).hexdigest() == entry['sha256']
                and _text_digest(installed) != _text_digest(shipped)):
            return previous
        return None

    result = []
    for name, entry in sorted(record['workflow'].items()):
        try:
            if name not in catalog['workflow'] or entry['customized']:
                continue
            raw = _bytes(child(child(home, 'workflow'), name + '.yaml'))
            if raw is None or sha256(raw).hexdigest() != entry['sha256']:
                continue
            versions = [stale('workflow', name)]
            versions.extend(stale('task', key) for key in _references(read_workflow_definition(home, name)))
            older = sorted({version for version in versions if version is not None})
            if older:
                result.append((name, ', '.join(map(str, older))))
        except (LifecycleError, WorkflowLoadError, OSError, ValueError, RuntimeError):
            continue
    return result


def profile_drift(home: Path, name: str, running_version: str) -> tuple[str, ...]:
    """Read-only, best-effort advice for a managed Profile, never a repair."""
    current = _version(running_version)
    if current is None:
        return ()
    try:
        validate_managed_name(name)
        if home.name != name or home.parent.name != 'profiles' or home.resolve() != home or not is_managed(home):
            return ()
    except (OSError, ValueError, RuntimeError):
        return ()
    plugin, workflows = None, []
    try:
        plugin = _older_plugin(home, current)
    except (LifecycleError, OSError, ValueError, RuntimeError):
        pass
    try:
        workflows = _older_workflows(home, current)
    except (LifecycleError, OSError, ValueError, RuntimeError):
        pass
    if not plugin and not workflows:
        return ()
    older = ([f'plugin ({plugin})'] if plugin else []) + [f'assets for {key} ({version})' for key, version in workflows]
    install = f'evolis install --profile {name}'
    commands = ([install] if plugin else []) + [f'{install} --upgrade-asset {key}' for key, _ in workflows]
    return (f'WARNING: Evolis CLI {current} is newer than Profile {name}: {"; ".join(older)}.',
            *commands, 'Then restart the Hermes session to load the updated plugin and assets.')


def config_mapping(cfg: dict, key: str) -> dict:
    value = cfg.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise LifecycleError(f"{key} must be a mapping")
    return value


def config_list(value, path: str, *, scalar_name: bool = False) -> list | None:
    if value is None:
        return None
    # Hermes config set on older builds can persist a quoted list literal.
    if isinstance(value, str):
        if value.strip().startswith("["):
            try:
                value = literal_eval(value.strip())
            except (SyntaxError, ValueError) as exc:
                raise LifecycleError(f"{path} must be a list") from exc
        elif scalar_name:
            return [value]
    if not isinstance(value, list):
        raise LifecycleError(f"{path} must be a list")
    return value


def resolve_root(python: Path, env: dict[str, str] | None = None) -> Path:
    code = (
        "import json; from hermes_constants import get_default_hermes_root; "
        "from hermes_cli.plugins_context import PluginContext; "
        "assert callable(PluginContext.inject_message); "
        "print(json.dumps(str(get_default_hermes_root().resolve())))"
    )
    result = subprocess.run([str(python), "-I", "-c", code], capture_output=True,
                            encoding="utf-8", errors="replace", env=generic_child_env(env))
    if result.returncode:
        raise LifecycleError("HERMES_PYTHON must point to a compatible Hermes runtime")
    try:
        root = Path(json.loads(result.stdout.splitlines()[-1]))
    except (IndexError, ValueError, TypeError) as exc:
        raise LifecycleError("could not resolve Hermes data root") from exc
    if not root.is_absolute() or root.parent == root:
        raise LifecycleError("invalid Hermes data root")
    return root.resolve()


class Installation:
    def __init__(self, root: Path, python: Path, profile: str = DEFAULT_PROFILE, *, running_version=None):
        validate_managed_name(profile)
        self.python = python
        self.root = root.resolve()
        self.name = profile
        self.running_version = running_version
        self.home = child(child(self.root, "profiles"), profile)
        self.marker = child(self.home, OWNER_FILE)
        self.config = child(self.home, "config.yaml")
        self.plugin = child(child(self.home, "plugins"), PLUGIN_ID)

    def profile(self) -> tuple[str, str]:
        if not self.home.exists():
            return "MISSING", str(self.home)
        if not is_managed(self.home):
            return "CONFLICT", "existing profile is not managed by Evolis; left untouched"
        if not self.config.exists():
            return "MISSING", "managed profile config.yaml is missing"
        if not self.config.is_file():
            return "CONFLICT", "profile config.yaml is not a file"
        return "OK", str(self.home)

    def ensure_profile(self) -> None:
        if not self.home.exists():
            env = {**generic_child_env(), "HERMES_HOME": str(self.root)}
            # A local install must not be redirected by the invoking TUI's attach URL.
            env.pop("HERMES_TUI_GATEWAY_URL", None)
            command = [str(self.python), "-I", "-m", "hermes_cli.main", "--profile", "default",
                       "profile", "create"]
            options = subprocess.run([*command, "--help"], env=env, check=True,
                                     stdout=subprocess.PIPE).stdout
            modern = b"--no-credentials" in options
            if modern and not os.path.lexists(self.root / 'config.yaml'):
                subprocess.run([*command, self.name, "--no-alias", "--no-credentials", "--no-skills"],
                               env=env, check=True)
                self.mark_profile()
            else:
                self.create_isolated_profile(command, env, no_credentials=modern)

        if not self.config.exists():
            atomic_write(self.config, b"{}\n")

    def mark_profile(self) -> None:
        if not self.home.is_dir() or self.home.resolve() != self.home or self.marker.exists():
            raise LifecycleError("Hermes did not create the expected dedicated profile")
        with self.marker.open("xb") as stream:
            stream.write(OWNER)

    def create_isolated_profile(self, command: list[str], env: dict[str, str], *, no_credentials=False) -> None:
        # Fresh-create can seed model settings from default independently of auth.
        # Never offer it the live default config as a seed.
        self.home.parent.mkdir(parents=True, exist_ok=True)
        # Hermes folds any descendant of its native data root back to that root.
        # Stage beside it, not underneath it; retain a same-volume atomic rename.
        with TemporaryDirectory(prefix=".evolis-bootstrap-", dir=self.root.parent) as temp:
            staging = Path(temp).resolve()
            isolated = {**generic_child_env(env), "HERMES_HOME": str(staging)}
            # Check isolation and launch in the same interpreter. A mismatch
            # must exit before importing or running the CLI, never as a retry.
            code = """\
import runpy, sys
from pathlib import Path
from hermes_constants import get_default_hermes_root
expected = Path(sys.argv.pop(1))
if get_default_hermes_root().resolve() != expected:
    sys.exit('Hermes did not honor isolated profile creation')
from hermes_cli.plugins_context import PluginContext
if not callable(PluginContext.inject_message):
    sys.exit('HERMES_PYTHON must point to a compatible Hermes runtime')
runpy.run_module('hermes_cli.main', run_name='__main__', alter_sys=True)
"""
            flags = ['--no-alias', '--no-skills']
            if no_credentials:
                flags.append('--no-credentials')
            subprocess.run([*command[:2], '-c', code, str(staging), *command[4:], self.name,
                            *flags], env=isolated, check=True)
            created = Installation(staging, self.python, self.name)
            created.mark_profile()
            if self.home.exists() or self.home.is_symlink():
                raise LifecycleError("dedicated profile appeared during creation; left untouched")
            created.home.rename(self.home)

    def default_model(self) -> dict[str, str]:
        """Allowlist scalar selection fields; do not copy the model block or credentials."""
        path = child(self.root, 'config.yaml')
        try:
            config = YAML(typ='safe').load(path.read_text(encoding='utf-8-sig')) if path.is_file() else None
        except (UnicodeError, YAMLError) as exc:
            raise LifecycleError('could not parse the default Profile model configuration') from exc
        raw = config.get('model') if isinstance(config, dict) else None
        model = (raw.get('default') or raw.get('model')) if isinstance(raw, dict) else raw
        if not isinstance(model, str) or not model.strip():
            raise LifecycleError('the default Profile has no configured model to inherit')
        selected = {'default': str(model)}
        if isinstance(raw, dict) and isinstance(raw.get('provider'), str) and raw['provider'].strip():
            selected['provider'] = str(raw['provider'])
        return selected

    def seed_model(self, selection: dict[str, str]) -> bool:
        if self.profile()[0] != 'OK':
            raise LifecycleError('model selection requires a managed Profile')
        yaml, config, _ = self.read_config()
        if config.get('model') not in (None, '', {}):
            return False
        config['model'] = selection
        text = StringIO()
        yaml.dump(config, text)
        atomic_write(self.config, text.getvalue().encode('utf-8'))
        return True

    def _payload_plan(self):
        return payload_plan(self.plugin)

    def payload(self) -> tuple[str, str]:
        try:
            _, states = self._payload_plan()
        except LifecycleError as exc:
            return "CONFLICT", str(exc)
        missing = [name if state == 'missing' else f'{name} (upgrade required)'
                   for name, state in states.items() if state != 'current']
        return ("MISSING", ", ".join(missing)) if missing else ("OK", str(self.plugin))

    def copy_payload(self) -> None:
        return copy_payload(self.plugin)

    def remove_payload(self) -> None:
        return remove_payload(self.plugin)

    def read_config(self):
        yaml = YAML()
        yaml.preserve_quotes = True
        cfg = yaml.load(self.config.read_text(encoding="utf-8-sig")) if self.config.exists() else {}
        cfg = {} if cfg is None else cfg
        if not isinstance(cfg, dict):
            raise LifecycleError("profile config must be a mapping")
        plugins = cfg.get("plugins", {})
        if not isinstance(plugins, dict):
            raise LifecycleError("plugins config must be a mapping")
        for key in ("enabled", "disabled"):
            if not isinstance(plugins.get(key, []), list):
                raise LifecycleError(f"plugins.{key} must be a list")
        entries = plugins.get("entries", {})
        if not isinstance(entries, dict) or not isinstance(entries.get(PLUGIN_ID, {}), dict):
            raise LifecycleError("plugins.entries.evolis must be a mapping")
        return yaml, cfg, plugins

    def update_config(self, key: str, install: bool) -> None:
        yaml, cfg, plugins = self.read_config()
        if key == "plugin_enabled":
            enabled = plugins.get("enabled", [])
            if (PLUGIN_ID in enabled) == install:
                return
            if install:
                cfg.setdefault("plugins", {}).setdefault("enabled", []).append(PLUGIN_ID)
            else:
                plugins["enabled"][:] = [name for name in enabled if name != PLUGIN_ID]
        elif key == "cli_toolset":
            toolsets = config_mapping(cfg, "platform_toolsets")
            cli = config_list(toolsets.get("cli"), "platform_toolsets.cli")
            if (cli is not None and PLUGIN_ID in cli) == install:
                return
            # Detach YAML aliases before editing a list that may be shared with
            # another platform. Preserve comments and existing toolset order.
            cli = deepcopy(cli) if cli is not None else ["hermes-cli"]
            if install:
                cli.append(PLUGIN_ID)
            else:
                for index in reversed(range(len(cli))):
                    if cli[index] == PLUGIN_ID:
                        del cli[index]
            toolsets["cli"] = cli
            cfg["platform_toolsets"] = toolsets
        else:
            entry = plugins.get("entries", {}).get(PLUGIN_ID, {})
            if install and entry.get(PERMISSION) is not True:
                cfg.setdefault("plugins", {}).setdefault("entries", {}).setdefault(PLUGIN_ID, {})[PERMISSION] = True
            elif not install and entry.get(PERMISSION) is True:
                del entry[PERMISSION]
                if not entry:
                    del plugins["entries"][PLUGIN_ID]
            else:
                return
        text = StringIO()
        yaml.dump(cfg, text)
        atomic_write(self.config, text.getvalue().encode("utf-8"))

    def enabled(self) -> tuple[str, str]:
        _, _, plugins = self.read_config()
        if PLUGIN_ID in plugins.get("disabled", []):
            return "CONFLICT", "evolis is explicitly disabled in plugins.disabled"
        return ("OK" if PLUGIN_ID in plugins.get("enabled", []) else "MISSING", "plugins.enabled[evolis]")

    def cli_toolset(self) -> tuple[str, str]:
        # Native Ink reads platform_toolsets.cli, not the legacy top-level toolsets.
        _, cfg, plugins = self.read_config()
        key = "platform_toolsets.cli"
        cli = config_list(config_mapping(cfg, "platform_toolsets").get("cli"), key) or []
        disabled = config_list(config_mapping(cfg, "agent").get("disabled_toolsets"),
                               "agent.disabled_toolsets", scalar_name=True) or []
        if any(str(name).strip() == PLUGIN_ID for name in disabled):
            return "CONFLICT", "evolis is explicitly disabled in agent.disabled_toolsets"
        if PLUGIN_ID in cli:
            return "OK", f"{key}[{PLUGIN_ID}]"
        # Hermes records plugin toolsets offered by its picker. For an active
        # plugin, absence from the selection after it was offered is an opt-out.
        known = config_list(config_mapping(cfg, "known_plugin_toolsets").get("cli"),
                            "known_plugin_toolsets.cli") or []
        if PLUGIN_ID in known and PLUGIN_ID in plugins.get("enabled", []):
            return "CONFLICT", "evolis is known in known_plugin_toolsets.cli but not selected in platform_toolsets.cli"
        return "MISSING", f"{key}[{PLUGIN_ID}]"

    def injection(self) -> tuple[str, str]:
        _, _, plugins = self.read_config()
        entry = plugins.get("entries", {}).get(PLUGIN_ID, {})
        key = f"plugins.entries.{PLUGIN_ID}.{PERMISSION}"
        if PERMISSION not in entry:
            return "MISSING", key
        return ("OK", key) if entry[PERMISSION] is True else ("CONFLICT", f"{key} is explicitly not true")

    def data(self) -> tuple[str, str]:
        missing = []
        for name in DATA:
            path = child(self.home, name)
            if not path.exists():
                missing.append(name)
            elif not path.is_dir():
                return "CONFLICT", f"not a data directory: {path}"
        return ("MISSING", ", ".join(missing)) if missing else ("OK", ", ".join(DATA))

    def ensure_data(self) -> None:
        for name in DATA:
            child(self.home, name).mkdir(exist_ok=True)


@dataclass(frozen=True)
class Component:
    name: str
    check: Callable
    install: Callable
    uninstall: Callable | None = None  # None means retain on uninstall.


COMPONENTS = (
    Component("profile", Installation.profile, Installation.ensure_profile),
    Component("plugin_entry", Installation.payload, Installation.copy_payload, Installation.remove_payload),
    Component("plugin_enabled", Installation.enabled,
              lambda i: i.update_config("plugin_enabled", True), lambda i: i.update_config("plugin_enabled", False)),
    Component("cli_toolset", Installation.cli_toolset,
              lambda i: i.update_config("cli_toolset", True), lambda i: i.update_config("cli_toolset", False)),
    Component("message_injection", Installation.injection,
              lambda i: i.update_config("message_injection", True), lambda i: i.update_config("message_injection", False)),
    Component("data_directories", Installation.data, Installation.ensure_data),
)


def inspect(target: Installation) -> dict[str, tuple[str, str]]:
    result = {}
    for component in COMPONENTS:
        try:
            result[component.name] = component.check(target)
        except (OSError, ValueError, YAMLError, LifecycleError) as exc:
            result[component.name] = ("CONFLICT", str(exc))
        if component.name == "profile" and result["profile"][0] == "CONFLICT":
            break
    return result


def inherit_model(target: Installation) -> int:
    status, _ = target.profile()
    if status == 'CONFLICT':
        return lifecycle('install', target)
    existing = target.read_config()[1].get('model')
    selection = target.default_model() if existing in (None, '', {}) else None
    result = lifecycle('install', target)
    if not result:
        print('Inherited the default Profile model selection.' if selection and target.seed_model(selection)
              else 'Kept the target Profile model selection.')
    return result


def lifecycle(command: str, target: Installation) -> int:
    before = inspect(target)
    conflict = any(status == "CONFLICT" for status, _ in before.values())
    if command == "install" and not conflict:
        for component in COMPONENTS:
            if before[component.name][0] == "MISSING":
                component.install(target)
    elif command == "uninstall" and not conflict and target.marker.is_file():
        for component in reversed(COMPONENTS):
            if component.uninstall is not None:
                component.uninstall(target)
    after = inspect(target) if command != "doctor" and not conflict else before
    if command == 'doctor' or (command == 'install' and all(status == 'OK' for status, _ in after.values())):
        from .updates import package_version

        version = target.running_version if target.running_version is not None else package_version()
        if command == 'install':
            _write_plugin_receipt(target.plugin, version)
        else:
            if (environment_value('EVOLIS_SECRET_ALLOW_KEYFILE') == '1'
                    or (target.home / 'evolis/secrets.key').exists()):
                print('WARNING: local secret keyfile mode stores the encryption key on disk; protect profile backups.', file=sys.stderr)
            for line in profile_drift(target.home, target.name, version):
                print(line, file=sys.stderr)
    for component in COMPONENTS:
        status, detail = after.get(component.name, ("SKIPPED", "profile is not managed"))
        if command == "uninstall" and not conflict:
            if component.uninstall is None and status == "OK":
                status = "RETAINED"
            elif component.uninstall is not None and status == "MISSING":
                status = "ABSENT"
        print(f"{status:9} {component.name}: {detail}")
    if command == "uninstall":
        return int(conflict or any(after[c.name][0] != "MISSING" for c in COMPONENTS if c.uninstall))
    return int(any(status != "OK" for status, _ in after.values()))
