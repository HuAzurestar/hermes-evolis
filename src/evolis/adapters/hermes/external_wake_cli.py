"""Local Hermes discovery and compatibility entry point for external wakes."""

import ipaddress
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
from collections.abc import Callable
from contextlib import closing, contextmanager
from contextvars import ContextVar
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, cast
from urllib.parse import urlsplit

from ruamel.yaml import YAML, YAMLError

from ...core import config  # noqa: TID252 - relocatable Hermes payload

if TYPE_CHECKING:
    from . import gateway_bridge

__all__ = ['LOCAL_SOURCES', 'OPT_IN', 'gateway_descriptor', 'local_gateway_profile', 'local_ws_url',
           'managed_yolo', 'private_node', 'resume_local_session', 'session_ownership',
           'identity_error', 'wake_guard', 'wake_current']

LOCAL_SOURCES = frozenset(('cli', 'oneshot', 'tui', 'desktop', 'local'))
_CLOSED_SESSIONS = frozenset(('cli_close', 'tui_close', 'new_session', 'resumed_other', 'branched'))

OPT_IN = 'EVOLIS_ALLOW_LOCAL_CLI_WAKE'


def _wake_enabled(enabled: bool | None, legacy_override: bool) -> bool:
    if enabled is not None:
        if legacy_override:
            config.legacy_env.warn_legacy_wake_env()
        return enabled
    # Preserve the exact legacy opt-in for callers outside the plugin.
    value = config.environment_value(OPT_IN)
    if value is not None:
        config.legacy_env.warn_legacy_wake_env()
    return value == '1'


def resume_local_session(profile_dir, session_id, text, *, enabled: bool | None = None, legacy_override: bool = False):
    """Submit only the opaque continuation wake via the existing local Gateway."""
    if not _wake_enabled(enabled, legacy_override):
        return {'status': 'disabled', 'reason': 'disabled'}
    bridge = cast('type[gateway_bridge.GatewayBridge]', import_module('.gateway_bridge', __package__).GatewayBridge)
    return bridge(profile_dir).submit_wake(session_id, text)

def private_node(path, kind, *, private=False):
    info = path.lstat()
    mask = 0o077 if private else 0o022
    return kind(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & mask


def local_gateway_profile(home):
    # Match Hermes's explicit --profile resolution from HERMES_HOME. Do not
    # follow an alias, a tombstoned name, or an overlay into a different store.
    if (not home.is_absolute() or home.resolve(strict=True) != home or str(home) != str(home).strip()
            or not private_node(home, stat.S_ISDIR) or (home / 'gateway.lock').is_symlink()):
        return None
    if home.parent.name != 'profiles':
        return 'default'
    if (home.name == 'default' or not config.profile.valid_name(home.name)
            or os.path.lexists(home.parent / '.deleted' / home.name)):
        return None
    return home.name


def _markers(raw):
    if raw is None or raw == '':
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _independent_worker(row, owner):
    # Hermes is_delegate_child_row: peer refresh can relabel source, but not
    # created_source. Never exempt an adopted, reset or conflicting edge.
    markers = _markers(row['model_config'])
    if markers is None or any(k in markers for k in ('_chat_adopted', '_reset_from', '_branched_from')):
        return False
    delegate = markers.get('_delegate_from')
    if delegate is not None and delegate != owner:
        return False
    return (row['created_source'] == 'subagent' or delegate == owner
            or (not row['created_source'] and row['source'] == 'subagent'))


def _desktop_owner(row):
    # The gateway policy label is gui before peer refresh and local afterwards.
    # Neither the mutable label nor the RPC alone proves Desktop provenance.
    return (row['created_source'] == 'desktop' and row['source'] in ('local', 'desktop', 'gui')
            and row['id'].startswith('local-') and row['chat_id'] == row['id'])


def _owner_state(conn, session_id, desktop=False):
    conn.row_factory = sqlite3.Row
    conn.execute('BEGIN')  # Read the root and its immediate edges in one snapshot.
    columns = {row['name'] for row in conn.execute('PRAGMA table_info(sessions)')}
    # Older stores lack immutable surface provenance. Only a positively
    # identified worker may be ignored; unknown descendants still fence resume.
    if 'created_source' in columns:
        query = '''SELECT id, source, end_reason, chat_id, parent_session_id, created_source, model_config
                     FROM sessions WHERE id = ? OR parent_session_id = ?'''
    elif 'model_config' in columns:
        query = '''SELECT id, source, end_reason, chat_id, parent_session_id, NULL AS created_source, model_config
                     FROM sessions WHERE id = ? OR parent_session_id = ?'''
    else:
        query = '''SELECT id, source, end_reason, chat_id, parent_session_id, NULL AS created_source,
                          NULL AS model_config FROM sessions WHERE id = ? OR parent_session_id = ?'''
    owners = (session_id,) if session_id.startswith('local-') else (None, '', session_id)
    target = None
    for row in conn.execute(query, (session_id, session_id)):
        if row['id'] == session_id:
            target = row
        elif not _independent_worker(row, session_id):
            return 'foreign'
    if (not target or target['parent_session_id'] is not None or not (
            _desktop_owner(target) if desktop or target['source'] == 'gui' else target['source'] in LOCAL_SOURCES)
            or target['chat_id'] not in owners or target['end_reason'] in ('compression', 'session_reset')):
        return 'foreign'
    markers = _markers(target['model_config'])
    if (markers is None or target['created_source'] not in (None, '', *LOCAL_SOURCES)
            or any(k in markers for k in ('_delegate_from', '_reset_from', '_branched_from', '_chat_adopted'))):
        return 'foreign'
    if target['created_source'] == 'desktop' and target['end_reason'] not in (
            None, '', 'agent_close', 'ws_orphan_reap', 'startup_orphan_reap'):
        return 'closed'
    return 'closed' if target['end_reason'] in _CLOSED_SESSIONS else 'owned'


def session_ownership(home, session_id, *, desktop=False):
    db = home / 'state.db'
    if not private_node(db, stat.S_ISREG):
        return 'foreign'
    for suffix in ('-wal', '-shm', '-journal'):
        sidecar = db.with_name(db.name + suffix)
        try:
            if not private_node(sidecar, stat.S_ISREG):
                return 'foreign'
        except FileNotFoundError:
            pass
    with closing(sqlite3.connect(f'{db.as_uri()}?mode=ro', uri=True, timeout=0.2)) as conn:
        return _owner_state(conn, session_id, desktop)


def identity_error(info, profile, session_id=None):
    """Authenticate the RPC alias against the original local row, never a global gui allowlist."""
    if not isinstance(info, dict):
        return 'session_identity_changed'
    source = info.get('source')
    desktop = source in ('gui', 'desktop') and session_id is not None
    if info.get('profile_id') != profile:
        return 'profile_mismatch' if desktop else 'session_identity_changed'
    if desktop:
        if session_ownership(Path(profile), session_id, desktop=True) != 'owned':
            return 'desktop_origin_mismatch'
    elif not isinstance(source, str) or source not in LOCAL_SOURCES:
        return 'session_identity_changed'
    return None


# Preserve the existing three-argument transport callback. The final fence is
# task-local and checked after the potentially slow Gateway attach and resume.
_WAKE_CHECK: ContextVar[Callable[[], bool] | None] = ContextVar('evolis_wake_check', default=None)


@contextmanager
def wake_guard(check):
    token = _WAKE_CHECK.set(check)
    try:
        yield
    finally:
        _WAKE_CHECK.reset(token)


def wake_current():
    check = _WAKE_CHECK.get()
    return check is None or check()


def _launcher(home):
    # No relative PATH entries (including empty entries). Keep only basic
    # process identity/locale; provider config remains in the selected profile.
    # In particular do not inherit remote gateway routing, Python overrides,
    # approval bypass flags, or unrelated credentials from the parent.
    path = os.pathsep.join(entry for entry in os.get_exec_path() if os.path.isabs(entry))
    if not path or not (found := shutil.which('hermes', path=path)):
        return None, None
    executable = Path(found).resolve(strict=True)
    info = executable.stat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.geteuid())
            or info.st_mode & 0o022 or not os.access(executable, os.X_OK)):
        return None, None
    env = config.environment.selected_environment(('HOME', 'USER', 'LOGNAME', 'LANG', 'LC_ALL', 'LC_CTYPE'))
    env.update(PATH=path, HERMES_HOME=str(home))
    return str(executable), env


def local_ws_url(url, origin):
    if not isinstance(url, str) or not re.fullmatch(r'ws://(?:[0-9.]+|\[[0-9a-fA-F:]+\]):[0-9]+/api/ws', url):
        return False
    try:
        parsed = urlsplit(url)
        return (parsed.port is not None and parsed.port > 0 and parsed.hostname is not None
                and ipaddress.ip_address(parsed.hostname).is_loopback and origin == 'http://' + parsed.netloc)
    except ValueError:
        return False


def managed_yolo(home):
    # Explicit manual/unknown configuration never becomes YOLO. Native
    # catastrophic floors and plugin controls still apply on managed sessions.
    try:
        with (home / 'config.yaml').open(encoding='utf-8') as config_file:
            settings = YAML(typ='safe').load(config_file)
    except (OSError, YAMLError):
        return False
    approvals = settings.get('approvals', {}) if isinstance(settings, dict) else {}
    return isinstance(approvals, dict) and approvals.get('mode') in ('smart', 'off')


def gateway_descriptor(home, profile):
    """Execute Hermes's read-only attach CLI, never a chat subprocess."""
    executable, env = _launcher(home)
    if executable is None:
        return None
    argv = [executable, '--profile', profile, 'gateway', 'attach', '--json']
    text = ''  # No prompt, credential or transport options enter this command.
    result = subprocess.run(argv, input=text.encode('ascii'), cwd=home, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            timeout=10, check=False, shell=False)
    if not isinstance(result.stdout, bytes):
        raise ValueError('Invalid Gateway attach output.')
    return result
