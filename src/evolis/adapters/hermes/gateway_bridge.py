"""Narrow client for an existing, profile-scoped Hermes Gateway owner.

A local lease serializes Evolis mutations, not Hermes viewers. The Gateway
still owns admission, execution and approval settlement. No operation starts
or recovers a Gateway or returns raw RPC frames, command text or credentials.
"""

import hashlib
import ipaddress
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import stat
import struct
import subprocess
import time
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from ruamel.yaml import YAML, YAMLError

from ...core import config  # noqa: TID252 - Hermes loads the bundled plugin under its own namespace.

_WIRE_ERRORS: tuple[type[Exception], ...] = (OSError, ValueError, RecursionError)
try:
    from websockets.exceptions import WebSocketException
    from websockets.sync.client import connect
except ImportError:  # Older/minimal installations report degraded, never dead.
    connect = None
else:
    _WIRE_ERRORS += (WebSocketException,)

try:
    import fcntl
except ImportError:  # No unsafe lockless fallback on unsupported platforms.
    fcntl = None

COOLDOWN_SECONDS = 120
_ATTACH_SECONDS = 10
_RPC_SECONDS = 25
_FRAME_BYTES = 8 * 1024 * 1024
_PROTOCOL = 'hermes-gateway-v1'
_TICKET_PREFIX = 'hermes-gateway-ticket.'
_TICKET = re.compile(r'[A-Za-z0-9._~-]{1,4096}')
_IDENTITY = re.compile(r'[0-9a-f]{32}')
_HOLDER_PID = re.compile(r'(?:^|:)pid=([1-9][0-9]{0,9})(?::|$)')
_SESSION_ID = re.compile(r'(?:local-[0-9a-f]{64}|[0-9]{8}_[0-9]{6}_[0-9a-f]{6,12})')
_WAKE = re.compile(r'\[Evolis continuation:[0-9a-f]{32}\]')
_LOCAL_SOURCES = frozenset(('cli', 'oneshot', 'tui', 'desktop', 'local'))
_CLOSED_SESSIONS = frozenset(('cli_close', 'new_session', 'resumed_other', 'branched', 'ws_orphan_reap'))
_CHOICES = ('once', 'session', 'always', 'deny')
# Keep the old cooldown namespace on migration. Never store a ticket or prompt.
_STATE_DIR = '.evolis-cli-wake'
_TIMESTAMP = struct.Struct('!Q')
# The WebSocket library can log handshake headers and raw frames at DEBUG.
_WIRE_LOGGER = logging.Logger(__name__ + '.wire', logging.CRITICAL + 1)


class GatewayBridgeError(RuntimeError):
    """A bounded status/reason, never a subprocess or wire exception."""

    def __init__(self, status, reason):
        self.status = status
        self.reason = reason
        super().__init__(reason)

    def result(self):
        return dict(status=self.status, reason=self.reason)


def _refuse(reason):
    return GatewayBridgeError('refused', reason)


def _degraded(reason):
    return GatewayBridgeError('degraded', reason)


def _exact_id(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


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
    owned = bool(row and row[0] == session_id and row[1] in _LOCAL_SOURCES and row[2] != 'compression'
                 and row[3] in owners and not row[4])
    if owned and row[2] in _CLOSED_SESSIONS:
        raise GatewayBridgeError('dead', 'session_closed')
    return owned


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


def _turn_lease(home, session_id):
    # The exact non-lineage session was verified against the same local DB by
    # _target. Do not attach a viewer to infer a lease from a `running` flag.
    db = home / 'state.db'
    with closing(sqlite3.connect(f'{db.as_uri()}?mode=ro', uri=True, timeout=0.2)) as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_turn_leases'").fetchone() is None:
            return {}
        row = conn.execute('SELECT holder, expires_at FROM session_turn_leases WHERE conversation_id = ?',
                           (session_id,)).fetchone()
    if not row or not isinstance(row[0], str) or not isinstance(row[1], (int, float)) or not math.isfinite(row[1]):
        return {}
    holder, expires = row
    if expires <= time.time() or not (pid := _HOLDER_PID.search(holder)):
        return {}
    try:
        os.kill(int(pid[1]), 0)  # Existence probe, no signal is delivered.
    except (OSError, OverflowError):
        return {}
    return {'lease_id': hashlib.sha256(holder.encode('utf-8')).hexdigest(), 'lease_expires_at': expires}

def _local_ws_url(url, origin):
    if not isinstance(url, str) or not re.fullmatch(r'ws://(?:[0-9.]+|\[[0-9a-fA-F:]+\]):[0-9]+/api/ws', url):
        return False
    try:
        parsed = urlsplit(url)
        return (parsed.port is not None and parsed.port > 0 and parsed.hostname is not None
                and ipaddress.ip_address(parsed.hostname).is_loopback and origin == 'http://' + parsed.netloc)
    except ValueError:
        return False


def _attach(home, profile):
    executable, env = _launcher(home)
    if executable is None:
        raise _degraded('cli_unavailable')
    argv = [executable, '--profile', profile, 'gateway', 'attach', '--json']
    try:
        result = subprocess.run(  # noqa: S603 - explicitly resolved, owned executable and fixed argv
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd=home, env=env, timeout=_ATTACH_SECONDS, check=False, shell=False)
        if len(result.stdout) > 65536:  # noqa: PLR2004 - descriptor upper bound
            raise _degraded('invalid_attach')
        body = json.loads(result.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError, RecursionError):
        raise _degraded('attach_unavailable') from None
    if not isinstance(body, dict):
        raise _degraded('invalid_attach')
    state, endpoint = body.get('state'), body.get('endpoint')
    if state == 'absent' and endpoint is None and result.returncode == 5:  # noqa: PLR2004 - Hermes absent exit code
        raise _degraded('gateway_absent')
    draining = state == 'draining' and body.get('reason_code') == 'restart_wait'
    if result.returncode or not (state == 'ready' or draining):
        raise _degraded('gateway_not_ready')
    return _attach_target(home, body, endpoint, draining)


def _attach_target(home, body, endpoint, draining):
    if not isinstance(endpoint, dict) or endpoint.get('profile_id') != str(home):
        raise _degraded('profile_mismatch')
    epoch, instance = endpoint.get('authority_epoch'), endpoint.get('instance_id')
    if (endpoint.get('runtime_protocol') != 1 or type(epoch) is not int or epoch < 1
            or not _exact_id(instance, _IDENTITY) or body.get('protocol') != _PROTOCOL):
        raise _degraded('unsupported_gateway')
    url, ticket = body.get('url'), body.get('ticket')
    if not _local_ws_url(url, endpoint.get('api_origin')) or not _exact_id(ticket, _TICKET):
        raise _degraded('invalid_attach')
    protocols = [_PROTOCOL, _TICKET_PREFIX + ticket]
    if body.get('protocols') != protocols:
        raise _degraded('invalid_attach')
    return url, protocols, epoch, instance, draining


class _Rpc:
    def __init__(self, ws, session_id, owner, home):
        self._ws = ws
        self._request = 0
        self.session_id = session_id
        self.epoch, self.instance, self.draining = owner
        self.session_epoch = None
        self.profile = str(home)
        self._deadline = time.monotonic() + _RPC_SECONDS

    def call(self, method, **params):
        if time.monotonic() >= self._deadline:
            raise _degraded('gateway_rpc_unavailable')
        self._request += 1
        rid = self._request
        route = {'session_id': self.session_id} if self.session_id is not None else {}
        frame = {'jsonrpc': '2.0', 'id': rid, 'method': method, 'params': {**route, **params}}
        try:
            self._ws.send(json.dumps(frame))
            while (remaining := self._deadline - time.monotonic()) > 0:
                response = json.loads(self._ws.recv(timeout=remaining))
                if (isinstance(response, dict) and type(response.get('id')) is int
                        and response['id'] == rid and 'method' not in response):
                    return _rpc_result(response, method)
        except _WIRE_ERRORS:
            raise _degraded('gateway_rpc_unavailable') from None
        raise _degraded('gateway_rpc_unavailable')

    def mutate(self, method, **params):
        try:
            return self.call(method, **params)
        except GatewayBridgeError as exc:
            if exc.status in ('dead', 'refused'):
                raise
            raise GatewayBridgeError('uncertain', 'gateway_write_unconfirmed') from None

    def resume(self):
        res = self.call('session.resume', omit_messages=True)
        epoch = res.get('authority_epoch')
        if (res.get('session_id') != self.session_id or res.get('stored_session_id') != self.session_id
                or type(epoch) is not int or epoch < 1 or not res.get('subscription_id')
                or not _local_info(res.get('info'), self.profile)):
            raise _refuse('session_identity_changed')
        # The multiplexer runtime and the selected profile's session store
        # have independent authority epochs; admission receipts use the latter.
        self.session_epoch = epoch
        return res

    def pending(self):
        rows = self.call('approval.pending').get('approvals')
        if not isinstance(rows, list):
            raise _degraded('invalid_gateway_response')
        result = []
        for row in rows:
            if (not isinstance(row, dict) or not _exact_id(row.get('request_id'), _IDENTITY)
                    or not isinstance(row.get('choices'), list)):
                raise _degraded('invalid_gateway_response')
            choices = [choice for choice in _CHOICES if choice in row['choices']]
            if choices:
                result.append(dict(request_id=row['request_id'], choices=choices,
                                   authority_epoch=self.epoch, instance_id=self.instance))
        return result


def _rpc_result(response, method):
    if response.get('jsonrpc') != '2.0':
        raise _degraded('invalid_gateway_response')
    if 'error' in response:
        error = response['error']
        data = error.get('data') if isinstance(error, dict) else None
        reason = data.get('reason') if isinstance(data, dict) else None
        if reason == 'not_found' and method == 'session.info':
            raise GatewayBridgeError('dead', 'session_not_found')
        if reason == 'not_found' and method == 'approval.pending':
            # A stored, idle session need not have a live approval queue.
            return {'approvals': []}
        if reason in ('stale_generation', 'permission_denied', 'profile_mismatch', 'session_busy', 'runtime_draining'):
            raise _refuse(reason)
        raise _degraded('gateway_rpc_refused')
    result = response.get('result')
    if not isinstance(result, dict):
        raise _degraded('invalid_gateway_response')
    return result


def _local_info(info, profile):
    return (isinstance(info, dict) and info.get('profile_id') == profile
            and isinstance(info.get('source'), str) and info['source'] in _LOCAL_SOURCES)


@contextmanager
def _channel(home, profile, session_id):
    if connect is None:
        raise _degraded('websocket_client_unavailable')
    url, protocols, epoch, instance, draining = _attach(home, profile)
    # The sync client does not follow HTTP redirects. Disable proxies explicitly
    # even for loopback, and never put the ticket into the URL, argv, or logs.
    try:
        ws = connect(url, subprotocols=protocols, proxy=None, compression=None,
                     open_timeout=_ATTACH_SECONDS, close_timeout=1, max_size=_FRAME_BYTES, logger=_WIRE_LOGGER)
    except _WIRE_ERRORS:
        raise _degraded('gateway_connect_failed') from None
    try:
        if ws.subprotocol != _PROTOCOL:
            raise _degraded('gateway_protocol_mismatch')
        yield _Rpc(ws, session_id, (epoch, instance, draining), home)
    finally:
        # A stale or refused operation is not a WebSocket internal error.
        ws.close()


def _cooldown(fd):
    previous = os.read(fd, _TIMESTAMP.size + 1)
    now = time.time_ns()
    if previous:
        if len(previous) != _TIMESTAMP.size:
            raise _refuse('invalid_cooldown')
        if now - _TIMESTAMP.unpack(previous)[0] < COOLDOWN_SECONDS * 1_000_000_000:
            raise _refuse('cooldown')
    return now


def _reserve_wake(fd, now):
    # Persist before sending: another worker cannot immediately retry a write
    # with an uncertain outcome. After reboot the Gateway also deduplicates it.
    os.lseek(fd, 0, os.SEEK_SET)
    if os.write(fd, _TIMESTAMP.pack(now)) != _TIMESTAMP.size:
        raise _refuse('cooldown_write_failed')
    os.fsync(fd)


@contextmanager
def _lease(home, session_id):
    if fcntl is None or not hasattr(os, 'O_NOFOLLOW'):
        raise _refuse('unsupported_platform')
    state = home / _STATE_DIR
    state.mkdir(mode=0o700, exist_ok=True)
    if not _private_node(state, stat.S_ISDIR, private=True):
        raise _refuse('unsafe_lock_directory')
    fd = os.open(state / session_id, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or info.st_mode & 0o077):
            raise _refuse('unsafe_lock_file')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise _refuse('busy') from None
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _local_errors():
    try:
        yield
    except (OSError, sqlite3.Error, ValueError, TypeError):
        raise _degraded('local_state_unavailable') from None


def _confirmed_receipt(rpc, admission_id, receipt):
    ref = receipt.get('ref')
    return (receipt.get('admission_id') == admission_id and receipt.get('authority_epoch') == rpc.session_epoch
            and ref == {'profile_id': rpc.profile, 'session_id': rpc.session_id}
            and receipt.get('status') in ('queued', 'started', 'terminal'))


def _managed_yolo(home):
    # Explicit manual/unknown configuration never becomes YOLO. Native
    # catastrophic floors and plugin controls still apply on managed sessions.
    try:
        with (home / 'config.yaml').open(encoding='utf-8') as config_file:
            settings = YAML(typ='safe').load(config_file)
    except (OSError, YAMLError):
        return False
    approvals = settings.get('approvals', {}) if isinstance(settings, dict) else {}
    return isinstance(approvals, dict) and approvals.get('mode') in ('smart', 'off')


def _submit(rpc, text):
    # Stable across processes and retries; never reuse this key for a different payload.
    submission = 'evolis-wake:' + hashlib.sha256(text.encode('ascii')).hexdigest()
    result = rpc.mutate('prompt.submit', text=text, submission_id=submission)
    admission = result.get('admission_id')
    if not isinstance(admission, str) or not admission or not _confirmed_receipt(rpc, admission, result):
        raise GatewayBridgeError('uncertain', 'gateway_admission_unconfirmed')
    try:
        receipt = rpc.call('prompt.receipt', admission_id=admission)
        if _confirmed_receipt(rpc, admission, receipt):
            return dict(status='scheduled', reason='gateway_admitted')
    except GatewayBridgeError:
        pass
    raise GatewayBridgeError('uncertain', 'gateway_admission_unconfirmed')


def _approval_generation(snapshot, request_id, choice):
    generation, prompts = snapshot.get('execution_generation'), snapshot.get('prompts')
    if snapshot.get('running') is not True or type(generation) is not int or not isinstance(prompts, list):
        raise _refuse('stale_approval')
    matches = [p for p in prompts if isinstance(p, dict) and p.get('kind') == 'approval'
               and p.get('prompt_id') == request_id and p.get('execution_generation') == generation
               and isinstance(p.get('choices'), list) and choice in p['choices']]
    if len(matches) != 1:
        raise _refuse('stale_approval')
    return generation


def _respond(rpc, request_id, choice):
    matches = [p for p in rpc.pending() if p['request_id'] == request_id and choice in p['choices']]
    if len(matches) != 1:
        raise _refuse('stale_approval')
    generation = _approval_generation(rpc.resume(), request_id, choice)
    if rpc.call('approval.received', request_id=request_id).get('acknowledged') is not True:
        raise _refuse('stale_approval')
    response = rpc.mutate('approval.respond', choice=choice, execution_generation=generation, prompt_id=request_id)
    if response.get('prompt_id') != request_id:
        raise GatewayBridgeError('uncertain', 'gateway_approval_unconfirmed')
    if response.get('status') == 'already_resolved':
        raise _refuse('stale_approval')
    try:
        if response.get('status') == 'resolved' and not any(p['request_id'] == request_id for p in rpc.pending()):
            return dict(status='resolved', reason='gateway_approval_resolved')
    except GatewayBridgeError:
        pass
    raise GatewayBridgeError('uncertain', 'gateway_approval_unconfirmed')


class GatewayBridge:
    """Local profile transport; Run authority remains with the calling surface."""

    def __init__(self, profile_root):
        self._root = profile_root

    def _target(self, session_id):
        if not _exact_id(session_id, _SESSION_ID):
            raise _refuse('invalid_session_id')
        home = Path(self._root)
        profile = _profile(home)
        if profile is None:
            raise _refuse('invalid_profile')
        if not _owns_session(home, session_id):
            raise GatewayBridgeError('not_local', 'session_not_local')
        return home, profile

    @contextmanager
    def lease(self, session_id):
        """Hold the private per-session Evolis mutation lease, or raise a bounded error.

        Mutation methods take this same lease internally; do not nest them in
        this context. Run callers must separately hold their Run binding lock.
        """
        with _local_errors():
            home, _ = self._target(session_id)
            with _lease(home, session_id):
                yield

    def session_info(self, session_id):
        """Read local scope/liveness; never mount a viewer or expose inventory."""
        try:
            with _local_errors():
                home, profile = self._target(session_id)
                with _channel(home, profile, session_id) as rpc:
                    info = rpc.call('session.info')
                    if not _local_info(info, rpc.profile):
                        raise _refuse('session_identity_changed')
                    if rpc.draining:
                        return dict(status='degraded', reason='gateway_draining')
                    return dict(status='ready', reason='gateway_session_verified', **_turn_lease(home, session_id))
        except GatewayBridgeError as exc:
            return exc.result()

    def pending_approvals(self, session_id):
        """Read safe exact prompt identities without claiming or acknowledging them."""
        try:
            with _local_errors():
                home, profile = self._target(session_id)
                with _channel(home, profile, session_id) as rpc:
                    return dict(status='ready', approvals=rpc.pending())
        except GatewayBridgeError as exc:
            return exc.result()

    def respond_approval(self, session_id, *, request_id, authority_epoch, instance_id, choice):
        """Settle one exact pending prompt, only on an explicit operator choice.

        The caller authenticates that decision and holds/rechecks the Run
        binding lock. The Gateway checks the current execution generation.
        """
        if (not _exact_id(request_id, _IDENTITY) or not _exact_id(instance_id, _IDENTITY)
                or type(authority_epoch) is not int or choice not in _CHOICES):
            return _refuse('invalid_approval_choice').result()
        try:
            with _local_errors():
                home, profile = self._target(session_id)
                with _lease(home, session_id), _channel(home, profile, session_id) as rpc:
                    if (rpc.epoch, rpc.instance) != (authority_epoch, instance_id):
                        raise _refuse('stale_approval')
                    return _respond(rpc, request_id, choice)
        except GatewayBridgeError as exc:
            return exc.result()

    def submit_handoff(self, session_id, *, run_id, binding_epoch):
        """Notify the replacement Session; its authenticated reconnect retrieves the context."""
        if not _exact_id(run_id, _IDENTITY) or type(binding_epoch) is not int or binding_epoch <= 1:
            return _refuse('invalid_handoff_identity').result()
        text = (f'Evolis operator handoff: Run {run_id}, binding epoch {binding_epoch}. '
                'Reconnect to that Run using evolis_run(run_id=...). Read the committed handoff context '
                'and report the current Task and next gate. This notification is not approval for any '
                'protected operation or permission to execute commands. Do not redispatch an existing Await.')
        try:
            with _local_errors():
                home, profile = self._target(session_id)
                with _lease(home, session_id), _channel(home, profile, session_id) as rpc:
                    if rpc.draining:
                        raise _degraded('gateway_draining')
                    rpc.resume()
                    return _submit(rpc, text)
        except GatewayBridgeError as exc:
            return exc.result()

    def create_handoff_session(self, *, run_id, revision):
        """Mint one local managed Session for this exact handoff source revision."""
        if not _exact_id(run_id, _IDENTITY) or type(revision) is not int or revision < 0:
            return _refuse('invalid_handoff_identity').result()
        try:
            with _local_errors():
                home = Path(self._root)
                profile = _profile(home)
                if profile is None:
                    raise _refuse('invalid_profile')
                with _channel(home, profile, None) as rpc:
                    if rpc.draining:
                        raise _degraded('gateway_draining')
                    key = hashlib.sha256(f'evolis-handoff:{run_id}:{revision}'.encode('ascii')).hexdigest()
                    created = rpc.mutate('session.create', request_id=key, yolo=_managed_yolo(home))
                    session_id = created.get('session_id')
                    if (not _exact_id(session_id, _SESSION_ID) or created.get('stored_session_id') != session_id
                            or not _local_info(created.get('info'), str(home))):
                        raise GatewayBridgeError('uncertain', 'gateway_session_unconfirmed')
                    return dict(status='ready', session_id=session_id)
        except GatewayBridgeError as exc:
            return exc.result()

    def submit_wake(self, session_id, text):
        """Admit only a well-formed opaque Evolis wake; never send approval choices."""
        if not _exact_id(session_id, _SESSION_ID):
            return _refuse('invalid_session_id').result()
        if not _exact_id(text, _WAKE):
            return _refuse('invalid_wake_token').result()
        try:
            with _local_errors():
                home, profile = self._target(session_id)
                with _lease(home, session_id) as fd:
                    now = _cooldown(fd)
                    with _channel(home, profile, session_id) as rpc:
                        if rpc.draining:
                            raise _degraded('gateway_draining')
                        rpc.resume()
                        _reserve_wake(fd, now)
                        return _submit(rpc, text)
        except GatewayBridgeError as exc:
            return exc.result()
