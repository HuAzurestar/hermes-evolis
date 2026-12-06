"""Opt-in local CLI transport for an already-authorized External Await wake.

The host must verify local origin and recheck the Run/claim before calling this
fallback after native injection refuses. This module does not authorize Run
execution or consume the delivery. Even a zero exit is only a CLI result; the
continuation receipt remains authoritative.
"""

from contextlib import closing
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import struct
import subprocess
import time

from ...core import config

try:
    import fcntl
except ImportError:  # No unsafe lockless fallback on unsupported platforms.
    fcntl = None

OPT_IN = 'EVOLIS_ALLOW_LOCAL_CLI_WAKE'
CLI_TIMEOUT_SECONDS = 60
COOLDOWN_SECONDS = 120
_SESSION_ID = re.compile(r'(?:local-[0-9a-f]{64}|[0-9]{8}_[0-9]{6}_[0-9a-f]{6,12})')
_WAKE = re.compile(r'\[Evolis continuation:[0-9a-f]{32}\]')
_LOCAL_SOURCES = {'cli', 'oneshot', 'tui', 'desktop', 'local'}
_STATE_DIR = '.evolis-cli-wake'
_TIMESTAMP = struct.Struct('!Q')


def _private_node(path, kind, *, private=False):
    info = path.lstat()
    mask = 0o077 if private else 0o022
    return kind(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & mask


def _profile(home):
    # Match Hermes's explicit --profile resolution from HERMES_HOME. Do not
    # follow an alias, a tombstoned name, or an overlay into a different store.
    if (not home.is_absolute() or home.resolve(strict=True) != home or str(home) != str(home).strip()
            or not _private_node(home, stat.S_ISDIR) or (home / 'gateway.lock').is_symlink()):
        return None
    if home.parent.name != 'profiles':
        return 'default'
    if (home.name == 'default' or not config.profile.valid_name(home.name)
            or os.path.lexists(home.parent / '.deleted' / home.name)):
        return None
    return home.name


def _owns_session(home, session_id):
    db = home / 'state.db'
    if not _private_node(db, stat.S_ISREG):
        return False
    for suffix in ('-wal', '-shm', '-journal'):
        sidecar = db.with_name(db.name + suffix)
        try:
            if not _private_node(sidecar, stat.S_ISREG):
                return False
        except FileNotFoundError:
            pass
    # Hermes can read a descendant's history and attach its logical owner
    # instead. Require the canonical row to name itself as owner, and reject
    # any descendant conservatively rather than copying Hermes's lineage rules.
    with closing(sqlite3.connect(f'{db.as_uri()}?mode=ro', uri=True, timeout=0.2)) as conn:
        row = conn.execute('''
            SELECT id, source, end_reason, chat_id,
                   EXISTS (SELECT 1 FROM sessions child WHERE child.parent_session_id = target.id)
              FROM sessions target WHERE id = ?
        ''', (session_id,)).fetchone()
    owners = (session_id,) if session_id.startswith('local-') else (None, '', session_id)
    return bool(row and row[0] == session_id and row[1] in _LOCAL_SOURCES and row[2] != 'compression'
                and row[3] in owners and not row[4])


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


def _refuse(reason):
    return {'status': 'refused', 'reason': reason}


def _run_locked(home, profile, session_id, text, executable, env):
    assert fcntl is not None  # Checked before touching the profile.
    state = home / _STATE_DIR
    state.mkdir(mode=0o700, exist_ok=True)
    if not _private_node(state, stat.S_ISDIR, private=True):
        return _refuse('unsafe_lock_directory')
    fd = os.open(state / session_id, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or info.st_mode & 0o077):
            return _refuse('unsafe_lock_file')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return _refuse('busy')
        previous = os.read(fd, _TIMESTAMP.size + 1)
        now = time.time_ns()
        if previous:
            if len(previous) != _TIMESTAMP.size:
                return _refuse('invalid_cooldown')
            elapsed = now - _TIMESTAMP.unpack(previous)[0]
            if elapsed < COOLDOWN_SECONDS * 1_000_000_000:
                return _refuse('cooldown')
        if not _owns_session(home, session_id):
            return {'status': 'not_local', 'reason': 'session_not_local'}
        # Persist before spawning: another supervisor must not immediately
        # replay an uncertain delivery after this process dies or times out.
        os.lseek(fd, 0, os.SEEK_SET)
        if os.write(fd, _TIMESTAMP.pack(now)) != _TIMESTAMP.size:
            return _refuse('cooldown_write_failed')
        os.fsync(fd)
        argv = [executable, '--profile', profile, 'chat', '--resume', session_id,
                '--oneshot', '--query-file', '-']
        try:
            result = subprocess.run(argv, input=text.encode('ascii'), cwd=home, env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    timeout=CLI_TIMEOUT_SECONDS, shell=False, check=False)
        except subprocess.TimeoutExpired:
            return {'status': 'uncertain', 'reason': 'cli_timeout'}
        except OSError:
            return {'status': 'failed', 'reason': 'cli_io_error'}
        if result.returncode:
            return {'status': 'uncertain', 'reason': 'cli_nonzero_exit'}
        # Compatibility with the wake journal: "scheduled" is not a receipt.
        return {'status': 'scheduled', 'reason': 'cli_zero_exit'}
    finally:
        os.close(fd)  # Keep the inode (and cooldown); release the flock.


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
    """Attempt one bounded wake. Result fields are fixed, non-sensitive codes."""
    if not _wake_enabled(enabled, legacy_override):
        return {'status': 'disabled', 'reason': 'disabled'}
    if fcntl is None or not hasattr(os, 'O_NOFOLLOW'):
        return _refuse('unsupported_platform')
    if not isinstance(session_id, str) or not _SESSION_ID.fullmatch(session_id):
        return _refuse('invalid_session_id')
    if not isinstance(text, str) or not _WAKE.fullmatch(text):
        return _refuse('invalid_wake_token')
    try:
        home = Path(profile_dir)
        profile = _profile(home)
        if profile is None:
            return _refuse('invalid_profile')
        executable, env = _launcher(home)
        if executable is None:
            return _refuse('cli_unavailable')
        return _run_locked(home, profile, session_id, text, executable, env)
    except (OSError, sqlite3.Error, ValueError, TypeError, RuntimeError):
        # Do not surface paths, CLI output, tokens, or injected error messages.
        return _refuse('local_state_unavailable')
