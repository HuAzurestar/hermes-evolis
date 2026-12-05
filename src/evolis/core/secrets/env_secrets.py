"""Private env_secret store. Only receipts may cross the tool boundary.

Call store_secrets under the Run writer lock after checking the interaction CAS.
For coupled publication use secret_transaction and publish the Run inside its block.
Lock order is always Run -> vault. Never pass submitted values through tool arguments.
"""
import base64
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys

from ..run_store import _publish, _writer_lock


class SecretError(ValueError):
    pass


__all__ = ['SecretError', 'cleanup_run_secrets', 'secret_transaction', 'select_secret',
           'store_secrets', 'validate_env_name']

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


def _key(root, source=None):
    create = source is None
    if create or source == 'keychain':
        account = hashlib.sha256(os.fsencode(root)).hexdigest()
        try:
            backend = _native_backend()
            if backend is not None:
                key = backend.get_password('evolis.env_secret.v1', account)
                if key is None and create:
                    key = _b64(os.urandom(32))
                    backend.set_password('evolis.env_secret.v1', account, key)
                if key is not None:
                    return 'keychain', _decode(key)
        except Exception:
            pass
    if (create or source == 'env') and 'EVOLIS_SECRET_MASTER_KEY' in os.environ:
        return 'env', _decode(os.environ['EVOLIS_SECRET_MASTER_KEY'])
    if (create or source == 'file') and os.environ.get('EVOLIS_SECRET_ALLOW_KEYFILE') == '1' and os.name != 'nt':
        path = root / 'evolis/secrets.key'
        try:
            key = _private_read(path)
        except FileNotFoundError:
            if not create:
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


def _load(root, path):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if os.path.lexists(path.with_suffix('.pending')):
        raise SecretError('Interrupted secret transaction; reconcile the profile vault before use.')
    try:
        old = json.loads(_private_read(path))
        if not isinstance(old, dict) or set(old) != {'index', 'source'} or old['source'] not in ('keychain', 'env', 'file'):
            raise SecretError('Invalid secret store.')
    except FileNotFoundError:
        old = None
    source, key = _key(root, None if old is None else old['source'])
    if len(key) != 32 or (old is not None and old['source'] != source):
        raise SecretError('Invalid secret key.')
    cipher = AESGCM(key)
    # Authenticate the index as well: a removed run entry must not silently select a profile credential.
    rows = {} if old is None else json.loads(_open(cipher, old['index'], _aad(root, 'index', source)))
    return old, source, cipher, hashlib.sha256(key).hexdigest()[:16], rows


def _save(path, root, source, cipher, rows):
    _publish(path, {'source': source, 'index': _seal(cipher, json.dumps(rows).encode(), _aad(root, 'index', source))})


def _paths(profile):
    root = Path(profile).resolve()
    parent = root / 'evolis'
    if parent.is_symlink():
        raise SecretError('Unsafe vault location.')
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
            _publish(pending, {'run_id': run_id})
            try:
                _save(path, root, source, cipher, rows)
                yield {'provided_keys': list(fields), 'scope': fields, 'stored_at': datetime.now(timezone.utc).isoformat(),
                       'key_fingerprint': fingerprint, 'injected': True}
            except BaseException:
                if old is None:
                    path.unlink(missing_ok=True)
                else:
                    _publish(path, old)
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
