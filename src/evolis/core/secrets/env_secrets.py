"""Private env_secret store. Only receipts may cross the tool boundary.

Call store_secrets under the Run writer lock after checking the interaction CAS.
For coupled publication use secret_transaction and publish the Run inside its block.
Lock order is always Run -> vault. Never pass submitted values through tool arguments.
"""
from __future__ import annotations

import base64
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import wraps
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
from typing import TYPE_CHECKING, Literal, NamedTuple, ParamSpec, TypeVar, cast, get_args

from ..config import environment
from .. import run_store

_writer_lock = run_store.writer_lock

if TYPE_CHECKING:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class SecretError(ValueError):
    pass


__all__ = [
    'KeySource', 'Scope', 'ScopedSecretMetadata', 'SecretError', 'cleanup_run_secrets',
    'deliver_scoped_secret', 'list_scoped_secrets', 'read_scoped_secret', 'rekey_scoped_vault',
    'revoke_scoped_secret', 'secret_transaction', 'select_secret', 'set_scoped_secret', 'store_secrets',
    'validate_env_name', 'vault_health',
]

_NAME = re.compile(r'[A-Z][A-Z0-9_]{1,63}\Z', re.ASCII)
_DENIED = frozenset('PATH HOME USER TMP TEMP TMPDIR SHELL ENV BASH_ENV IFS COMSPEC PATHEXT SYSTEMROOT WINDIR'.split())
_PREFIX = ('EVOLIS_', 'HERMES_', 'LD_', 'DYLD_', 'PYTHON', 'GIT_', 'SSH_', 'BASH', 'ZSH', 'NODE_', 'NPM_',
           'PERL', 'RUBY', 'BUNDLE_', 'JAVA_', 'SSL_', 'CURL_', 'HTTP_', 'HTTPS_', 'XDG_', 'GCONV_')


def validate_env_name(name):
    if (not isinstance(name, str) or not _NAME.fullmatch(name) or name in _DENIED or name.startswith(_PREFIX)
            or not name.endswith(('_TOKEN', '_KEY', '_SECRET', '_PASSWORD', '_CREDENTIAL'))):
        raise SecretError('Unsupported credential variable name.')
    return name


def _run(run_id):
    if not isinstance(run_id, str) or not re.fullmatch('[0-9a-f]{32}', run_id):
        raise SecretError('Invalid secret scope.')
    return run_id


def _b64(raw):
    return base64.urlsafe_b64encode(raw).decode('ascii')


def _decode(text):
    return base64.b64decode(text, altchars=b'-_', validate=True)


def _native_backend():
    # Do not discover arbitrary third-party keyring backends (including plaintext).
    if sys.platform == 'darwin':
        from keyring.backends.macOS import Keyring
    elif os.name == 'nt':
        from keyring.backends.Windows import WinVaultKeyring as Keyring
    elif sys.platform.startswith('linux'):
        from keyring.backends.SecretService import Keyring
    else:
        return None
    return Keyring()


def _private_read(path):
    if path.is_symlink():
        raise SecretError('Unsafe secret file.')
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    with os.fdopen(fd, 'rb') as src:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or (os.name != 'nt' and (st.st_uid != os.getuid() or st.st_mode & 0o077)):
            raise SecretError('Unsafe secret file permissions.')
        return src.read()


def _key(root, source=None, *, provision: bool = False):
    create = source is None
    if create or source == 'keychain':
        account = hashlib.sha256(os.fsencode(root)).hexdigest()
        try:
            backend = _native_backend()
            if backend is not None:
                key = backend.get_password('evolis.env_secret.v1', account)
                if key is None and (create or provision):
                    key = _b64(os.urandom(32))
                    backend.set_password('evolis.env_secret.v1', account, key)
                if key is not None:
                    return 'keychain', _decode(key)
        except Exception:
            pass
    if (create or source == 'env') and (key := environment.environment_value(environment.MASTER_KEY_ENV)) is not None:
        return 'env', _decode(key)
    if ((create or source == 'file')
            and environment.environment_value('EVOLIS_SECRET_ALLOW_KEYFILE') == '1' and os.name != 'nt'):
        path = root / 'evolis/secrets.key'
        try:
            key = _private_read(path)
        except FileNotFoundError:
            if not (create or provision):
                raise SecretError('Missing secret key.') from None
            key = os.urandom(32)
            with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'wb') as out:
                out.write(key)
                out.flush()
                os.fsync(out.fileno())
        return 'file', key
    raise SecretError('No secure secret key available.')


def _aad(root, *fields):
    return json.dumps(['evolis.secret/v1', str(root), *fields], separators=(',', ':')).encode()


def _seal(cipher, raw, aad):
    nonce = os.urandom(12)
    return _b64(nonce + cipher.encrypt(nonce, raw, aad))


def _open(cipher, text, aad):
    raw = _decode(text)
    return cipher.decrypt(raw[:12], raw[12:], aad)


def _load(root, path, *, must_exist: bool = False):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if os.path.lexists(path.with_suffix('.pending')):
        raise SecretError('Interrupted secret transaction; reconcile the profile vault before use.')
    try:
        old = json.loads(_private_read(path))
        if not isinstance(old, dict) or set(old) != {'index', 'source'} or old['source'] not in ('keychain', 'env', 'file'):
            raise SecretError('Invalid secret store.')
    except FileNotFoundError:
        if must_exist:
            raise
        old = None
    source, key = _key(root, None if old is None else old['source'])
    if len(key) != 32 or (old is not None and old['source'] != source):
        raise SecretError('Invalid secret key.')
    cipher = AESGCM(key)
    # Authenticate the index as well: a removed run entry must not silently select a profile credential.
    rows = {} if old is None else json.loads(_open(cipher, old['index'], _aad(root, 'index', source)))
    return old, source, cipher, hashlib.sha256(key).hexdigest()[:16], rows


def _save(path, root, source, cipher, rows):
    index = _seal(cipher, json.dumps(rows).encode(), _aad(root, 'index', source))
    run_store.publish_json(path, {'source': source, 'index': index})


def _paths(profile, *, create: bool = True):
    root = Path(profile).resolve()
    parent = root / 'evolis'
    if parent.is_symlink():
        raise SecretError('Unsafe vault location.')
    if create:
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != 'nt' and (parent.stat().st_uid != os.getuid() or parent.stat().st_mode & 0o022):
        raise SecretError('Unsafe vault directory permissions.')
    return root, parent / 'secrets.enc.json'


def _inputs(specs, values):
    if not isinstance(specs, (list, tuple)) or not 1 <= len(specs) <= 5 or not isinstance(values, dict):
        raise SecretError('Invalid secret form.')
    fields = {}
    for field in specs:
        name = validate_env_name(field['name'])
        scope = field.get('scope', 'run')
        required = field.get('required', True)
        if name in fields or scope not in ('run', 'profile') or type(required) is not bool:
            raise SecretError('Invalid secret field.')
        if required and not values.get(name):
            raise SecretError('A required secret is missing.')
        fields[name] = scope
    if values.keys() - fields.keys():
        raise SecretError('Unexpected secret field.')
    for val in values.values():
        if type(val) is not str or '\x00' in val or len(val.encode()) > 65536:
            raise SecretError('Invalid secret value.')
    return {name: fields[name] for name in values if values[name]}


@contextmanager
def secret_transaction(profile, run_id, specs, values):
    _run(run_id)
    try:
        fields = _inputs(specs, values)
        root, path = _paths(profile)
        with _writer_lock(path.with_suffix('.lock')):
            old, source, cipher, fingerprint, rows = _load(root, path)
            for name, scope in fields.items():
                owner = run_id if scope == 'run' else 'profile'
                rows.setdefault(owner, {})[name] = _seal(cipher, values[name].encode(), _aad(root, scope, owner, name))
            # A killed submitter cannot accidentally make a partially committed
            # credential usable. Only drop this fence after both publications.
            pending = path.with_suffix('.pending')
            run_store.publish_json(pending, {'run_id': run_id})
            try:
                _save(path, root, source, cipher, rows)
                yield {'provided_keys': list(fields), 'scope': fields, 'stored_at': datetime.now(timezone.utc).isoformat(),
                       'key_fingerprint': fingerprint, 'injected': True}
            except BaseException:
                if old is None:
                    path.unlink(missing_ok=True)
                else:
                    run_store.publish_json(path, old)
                pending.unlink()
                raise
            pending.unlink()
    except SecretError:
        raise
    except Exception:
        raise SecretError('Secret submission could not be committed.') from None


def store_secrets(profile, run_id, specs, values):
    with secret_transaction(profile, run_id, specs, values) as receipt:
        return receipt


def select_secret(profile: str | Path, run_id: str, name: str) -> str:
    """Resolve one credential for a reviewed consumer, preferring the Run's value."""
    _run(run_id)
    validate_env_name(name)
    try:
        root, path = _paths(profile)
        with _writer_lock(path.with_suffix('.lock')):
            if not path.is_file():
                raise SecretError('Credential unavailable.')
            _, _, cipher, _, rows = _load(root, path)
            for owner, scope in ((run_id, 'run'), ('profile', 'profile')):
                if name in rows.get(owner, {}):
                    return _open(cipher, rows[owner][name], _aad(root, scope, owner, name)).decode()
    except Exception:
        pass
    raise SecretError('Credential unavailable.')


def cleanup_run_secrets(profile, run_id):
    _run(run_id)
    root, path = _paths(profile)
    if not os.path.lexists(path):
        return
    try:
        with _writer_lock(path.with_suffix('.lock')):
            _, source, cipher, _, rows = _load(root, path)
            if rows.pop(run_id, None) is not None:
                _save(path, root, source, cipher, rows)
    except Exception:
        raise SecretError('Run credential cleanup failed.') from None


Scope = Literal['profile', 'project', 'run']
KeySource = Literal['keychain', 'env', 'file']
_PROJECT = re.compile(r'[a-z0-9][a-z0-9_-]{0,63}')
_PROJECT_OWNER_PREFIX = 'project:'  # Disjoint from legacy 'profile' and hexadecimal Run IDs.
_VALUE_LIMIT = 65536
_KEY_LENGTH = 32
_Rows = dict[str, dict[str, str]]


@dataclass(frozen=True)
class ScopedSecretMetadata:
    scope: Scope
    subject: str | None
    name: str


def _scope_owner(scope: Scope, subject: str | None) -> str:
    if scope == 'profile' and subject is None:
        return 'profile'
    if scope == 'project' and isinstance(subject, str) and _PROJECT.fullmatch(subject):
        return _PROJECT_OWNER_PREFIX + subject
    if scope == 'run' and isinstance(subject, str):
        _run(subject)
        return subject
    raise SecretError('Invalid secret scope.')


def _owner_scope(owner: str) -> Scope:
    if owner == 'profile':
        return 'profile'
    if owner.startswith(_PROJECT_OWNER_PREFIX):
        _scope_owner('project', owner.removeprefix(_PROJECT_OWNER_PREFIX))
        return 'project'
    _run(owner)
    return 'run'


def _exists(path: Path) -> bool:
    # Unlike is_file(), count a symlink as present so that the safe reader rejects it.
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


class _VaultPaths(NamedTuple):
    root: Path
    path: Path


@contextmanager
def _scoped_vault(profile: Path | str) -> Generator[_VaultPaths, None, None]:
    root, path = _paths(profile)
    with _writer_lock(path.with_suffix('.lock')):
        if _exists(path.with_suffix('.pending')):
            raise SecretError('Interrupted secret transaction.')
        yield _VaultPaths(root, path)


_P = ParamSpec('_P')
_R = TypeVar('_R')


def _safe_vault_errors(operation: Callable[_P, _R]) -> Callable[_P, _R]:
    @wraps(operation)
    def wrapped(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        try:
            return operation(*args, **kwargs)
        except Exception:
            error = SecretError('Scoped secret vault operation failed.')
        # Raise outside the exception handler and lock context. Decoder and
        # backend exceptions may contain material even in their chained context.
        raise error from None

    return wrapped


def _load_scoped(root: Path, path: Path, *, create: bool = False) -> tuple[KeySource, AESGCM, _Rows]:
    # Legacy operations also need the old envelope and fingerprint for the form receipt.
    _, source, cipher, _, rows = cast(
        'tuple[object, KeySource, AESGCM, str, _Rows]', _load(root, path, must_exist=not create),
    )
    return source, cipher, rows


def vault_health(profile: Path) -> Literal['absent', 'healthy', 'unavailable']:
    """Authenticate the existing vault index without locking, provisioning or resolving entries."""
    try:
        root, path = _paths(profile, create=False)
        if _exists(path.with_suffix('.pending')):
            return 'unavailable'
        if not _exists(path):
            return 'absent'
        return 'healthy' if isinstance(_load(root, path, must_exist=True)[4], dict) else 'unavailable'
    except FileNotFoundError:
        return 'absent'
    except Exception:
        # Crypto, file and keyring errors must not expose inputs or key material.
        return 'unavailable'


def _encode_value(value: object) -> bytes:
    try:
        raw = value.encode() if isinstance(value, str) else b''
    except UnicodeError:
        raw = b''
    if not raw or b'\x00' in raw or len(raw) > _VALUE_LIMIT:
        raise SecretError('Invalid secret value.')
    return raw


@_safe_vault_errors
def set_scoped_secret(profile: Path | str, *, scope: Scope, name: str, value: str,
                      subject: str | None = None) -> ScopedSecretMetadata:
    """Write only the named entry. Trusted callers must verify scope ownership first."""
    owner = _scope_owner(scope, subject)
    validate_env_name(name)
    raw = _encode_value(value)
    with _scoped_vault(profile) as (root, path):
        source, cipher, rows = _load_scoped(root, path, create=True)
        rows.setdefault(owner, {})[name] = _seal(cipher, raw, _aad(root, scope, owner, name))
        _save(path, root, source, cipher, rows)
    return ScopedSecretMetadata(scope, subject, name)


@_safe_vault_errors
def _resolve(profile: Path | str, scope: Scope, name: str, subject: str | None) -> tuple[str, str]:
    owner = _scope_owner(scope, subject)
    validate_env_name(name)
    with _scoped_vault(profile) as (root, path):
        _, _, cipher, fingerprint, rows = cast(
            'tuple[object, KeySource, AESGCM, str, _Rows]', _load(root, path, must_exist=True),
        )
        entry = rows.get(owner, {}).get(name)
        if entry is not None:
            return _open(cipher, entry, _aad(root, scope, owner, name)).decode(), fingerprint
    raise SecretError('Credential unavailable.')


def read_scoped_secret(profile: Path | str, *, scope: Scope, name: str, subject: str | None = None) -> str:
    """Resolve material for an already authorized trusted caller; never fall back."""
    return _resolve(profile, scope, name, subject)[0]


def deliver_scoped_secret(profile: Path, *, scope: Scope, name: str, subject: str | None,
                          consumer: Callable[[dict[str, str]], bool]) -> tuple[bool, str]:
    """Trusted post-spend boundary. Resolve the key fingerprint and entry under the same lock."""
    value, fingerprint = _resolve(profile, scope, name, subject)
    env = {name: value}
    try:
        succeeded = consumer(env) is True
    except Exception:
        # Child errors and non-boolean results must not cross the credential boundary.
        succeeded = False
    finally:
        env.clear()
    return succeeded, fingerprint


@_safe_vault_errors
def list_scoped_secrets(profile: Path | str, *, scope: Scope,
                        subject: str | None = None) -> tuple[ScopedSecretMetadata, ...]:
    """List only names and scope metadata, without decrypting entries."""
    owner = _scope_owner(scope, subject)
    with _scoped_vault(profile) as (root, path):
        if not _exists(path):
            return ()
        _, _, rows = _load_scoped(root, path)
        return tuple(ScopedSecretMetadata(scope, subject, name) for name in sorted(rows.get(owner, {})))


@_safe_vault_errors
def revoke_scoped_secret(profile: Path | str, *, scope: Scope, name: str, subject: str | None = None) -> bool:
    """Remove only the exact entry; return whether a live record was removed."""
    owner = _scope_owner(scope, subject)
    validate_env_name(name)
    with _scoped_vault(profile) as (root, path):
        if not _exists(path):
            return False
        source, cipher, rows = _load_scoped(root, path)
        bucket = rows.get(owner, {})
        if name not in bucket:
            return False
        del bucket[name]
        if not bucket:
            del rows[owner]
        _save(path, root, source, cipher, rows)
        return True


@_safe_vault_errors
def rekey_scoped_vault(profile: Path | str, *, target_source: KeySource) -> None:
    """Switch to an explicit different key source, retaining the old key for recovery.

    Read with the pinned source, re-encrypt every bucket (including legacy
    records), and replace the vault once. Requires access to both sources.
    """
    if target_source not in get_args(KeySource):
        raise SecretError('Invalid secret key source.')
    with _scoped_vault(profile) as (root, path):
        if not _exists(path):
            raise SecretError('Credential unavailable.')
        source, cipher, rows = _load_scoped(root, path)
        if target_source == source:
            raise SecretError('Rekey requires a different key source.')
        selected, key = _key(root, target_source, provision=True)
        if selected != target_source or len(key) != _KEY_LENGTH:
            raise SecretError('Invalid secret key.')
        replacement = type(cipher)(key)
        for owner, bucket in rows.items():
            scope = _owner_scope(owner)
            for name, entry in bucket.items():
                aad = _aad(root, scope, owner, name)
                bucket[name] = _seal(replacement, _open(cipher, entry, aad), aad)
        _save(path, root, target_source, replacement, rows)
