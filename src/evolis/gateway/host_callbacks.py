"""Private Unix endpoint and bounded, correlated callback frames. No Hermes imports."""

import ctypes
import fcntl
import hmac
import json
import os
import re
import secrets
import socket
import stat
import struct
import sys
from contextlib import suppress
from pathlib import Path
from queue import Empty, Queue
from threading import Lock
from time import monotonic

__all__ = ['Connection', 'Endpoint', 'IO_SECONDS', 'verify_uid']

IO_SECONDS = 2.0
_LIMIT = 1024 * 1024
_MAX_PENDING = 32
_FILE_MODE = 0o600
_KEY_LIMIT = 128
_KEY = re.compile(rb'([0-9a-f]{64}) ([0-9]+):([0-9]+)')
_ERROR = 'Host callback unavailable or outcome unknown'


def verify_uid(peer: socket.socket) -> None:
    if sys.platform == 'darwin':
        uid, gid = ctypes.c_uint(), ctypes.c_uint()
        getpeereid = ctypes.CDLL(None, use_errno=True).getpeereid
        getpeereid.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint)]
        getpeereid.restype = ctypes.c_int
        if getpeereid(peer.fileno(), ctypes.byref(uid), ctypes.byref(gid)) != 0:
            raise PermissionError(_ERROR)
        owner = uid.value
    elif sys.platform == 'linux':
        creds = struct.Struct('iII')
        _, owner, _ = creds.unpack(peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, creds.size))
    else:
        raise PermissionError(_ERROR)
    if owner != os.getuid():
        raise PermissionError(_ERROR)


def _check(info: os.stat_result, kind: int) -> None:
    if (stat.S_IFMT(info.st_mode) != kind or info.st_uid != os.getuid()
            or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != _FILE_MODE):
        raise PermissionError(_ERROR)


def _remove(path: Path, original: os.stat_result) -> None:
    with suppress(FileNotFoundError):
        if os.path.samestat(original, path.lstat()):
            path.unlink()


class Endpoint:
    """Bind a fresh capability to one socket inode and the daemon's directory lock."""

    def __init__(self, root: Path):
        self.directory = root.absolute() / 'evolis' / 'daemon'
        self.path = self.directory / 'h.sock'
        self.key = self.directory / 'h.key'
        self._owner: int | None = None
        self._files: dict[Path, os.stat_result] = {}

    def _directory(self) -> None:
        if self.directory.resolve(strict=True) != self.directory:
            raise PermissionError(_ERROR)
        for path in (self.directory.parent.parent, self.directory.parent, self.directory):
            info = path.lstat()
            mask = 0o077 if path == self.directory else 0o022
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & mask:
                raise PermissionError(_ERROR)

    def _read(self) -> re.Match[bytes]:
        _check(self.key.lstat(), stat.S_IFREG)
        fd = os.open(self.key, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            _check(info, stat.S_IFREG)
            data = os.read(fd, _KEY_LIMIT + 1)
            match = _KEY.fullmatch(data)
            if not match or len(data) > _KEY_LIMIT or not os.path.samestat(info, self.key.lstat()):
                raise PermissionError(_ERROR)
            return match
        finally:
            os.close(fd)

    def token(self) -> str:
        self._directory()
        fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            # An unlocked directory means a crashed worker, even if both files survived.
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                raise PermissionError(_ERROR)
            match = self._read()
            info = self.path.lstat()
            _check(info, stat.S_IFSOCK)
            if (info.st_dev, info.st_ino) != (int(match[2]), int(match[3])):
                raise PermissionError(_ERROR)
            return match[1].decode('ascii')
        finally:
            os.close(fd)

    def current(self, token: str) -> bool:
        try:
            return (bool(token) and hmac.compare_digest(token, self.token())
                    and all(os.path.samestat(info, path.lstat()) for path, info in self._files.items()))
        except (OSError, RuntimeError, TypeError, ValueError):
            return False

    def _clear_stale(self) -> None:
        if not os.path.lexists(self.key):
            return
        info = self.key.lstat()
        match = self._read()
        if os.path.lexists(self.path):
            old = self.path.lstat()
            _check(old, stat.S_IFSOCK)
            if (old.st_dev, old.st_ino) != (int(match[2]), int(match[3])):
                raise PermissionError(_ERROR)
            _remove(self.path, old)
        _remove(self.key, info)

    def publish(self, listener: socket.socket) -> str:
        self._directory()
        self._owner = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(self._owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._clear_stale()
            listener.bind(str(self.path))
            info = self.path.lstat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                raise PermissionError(_ERROR)
            self._files[self.path] = info
            os.chmod(self.path, _FILE_MODE, follow_symlinks=False)
            listener.listen()
            key = secrets.token_hex(32)
            data = f'{key} {info.st_dev}:{info.st_ino}'.encode('ascii')
            fd = os.open(self.key, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            try:
                self._files[self.key] = os.fstat(fd)
                if os.write(fd, data) != len(data) or not self.current(key):
                    raise PermissionError(_ERROR)
            finally:
                os.close(fd)
            return key
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self._owner is not None:
            try:
                if os.path.samestat(os.fstat(self._owner), self.directory.lstat()):
                    for path, original in self._files.items():
                        _remove(path, original)
            finally:
                os.close(self._owner)
                self._owner = None
                self._files.clear()


def _encode(frame: dict) -> bytes:
    body = bytearray()
    encoder = json.JSONEncoder(allow_nan=False, separators=(',', ':'))
    for chunk in encoder.iterencode(frame):
        if len(body) + len(chunk) > _LIMIT:
            raise ValueError(_ERROR)
        body.extend(chunk.encode('ascii'))
    return struct.pack('!I', len(body)) + body


class Connection:
    """One reader, serialized writes. Never replay a pending request on a new link."""

    def __init__(self, sock: socket.socket, endpoint: Endpoint, key: str):
        self.sock = sock
        self.sock.settimeout(IO_SECONDS)
        self._key = key
        self._endpoint = endpoint
        self._pending: dict[str, Queue[dict]] = {}
        self._lock = Lock()
        self._writer = Lock()
        self._closed = False

    def close(self) -> None:
        self.interrupt()
        self.sock.close()

    def interrupt(self) -> None:
        # Let the reader close the fd: closing it under poll can leave macOS blocked.
        with self._lock:
            if self._closed:
                return
            self._closed = True
            with suppress(OSError):
                self.sock.shutdown(socket.SHUT_RDWR)
            for pending in self._pending.values():
                pending.put({})
            self._pending.clear()

    def _exact(self, size: int, deadline: float) -> bytes:
        body = bytearray()
        while len(body) < size:
            chunk = self.sock.recv(size - len(body))
            if not chunk or monotonic() >= deadline:
                raise OSError(_ERROR)
            body.extend(chunk)
        return bytes(body)

    def _read(self, *, idle: bool = False) -> dict:
        while True:
            try:
                head = self.sock.recv(4)
            except TimeoutError:
                if idle and self._endpoint.current(self._key):
                    continue
                raise
            break
        if not head:
            raise OSError(_ERROR)
        deadline = monotonic() + IO_SECONDS
        size, = struct.unpack('!I', head + self._exact(4 - len(head), deadline))
        if size > _LIMIT:
            raise ValueError(_ERROR)
        frame = json.loads(self._exact(size, deadline).decode('utf-8'))
        if not isinstance(frame, dict) or not self._endpoint.current(self._key):
            raise ValueError(_ERROR)
        return frame

    def send(self, frame: dict) -> None:
        try:
            data = _encode(frame)
        except (TypeError, ValueError, RecursionError, OverflowError):
            if 'reply' not in frame or 'value' not in frame:
                raise
            # Unrepresentable results are unknown; prepare one negative reply before writing.
            data = _encode({'reply': frame['reply']})
        if not self._writer.acquire(timeout=IO_SECONDS):
            raise TimeoutError(_ERROR)
        try:
            if not self._endpoint.current(self._key):
                raise PermissionError(_ERROR)
            self.sock.sendall(data)
        except OSError:
            self.interrupt()
            raise
        finally:
            self._writer.release()

    def _proof(self, role: str, challenge: object) -> str:
        if not isinstance(challenge, str) or not re.fullmatch('[0-9a-f]{64}', challenge):
            raise ValueError(_ERROR)
        return hmac.digest(self._key.encode(), (role + challenge).encode(), 'sha256').hex()

    def authenticate(self, *, server: bool) -> None:
        # Distinct labels prevent reflection. Neither side transmits the Profile capability.
        verify_uid(self.sock)
        role, other = ('daemon', 'host') if server else ('host', 'daemon')
        challenge = secrets.token_hex(32)
        self.send({'challenge': challenge})
        self.send({'proof': self._proof(role, self._read().get('challenge'))})
        proof = self._read().get('proof')
        if not isinstance(proof, str) or not hmac.compare_digest(self._proof(other, challenge), proof):
            raise PermissionError(_ERROR)

    def register(self, routes: list[str]) -> None:
        self.send({'id': 'register', 'routes': routes})
        if self._read() != {'reply': 'register', 'value': True}:
            raise ValueError(_ERROR)

    def registration(self) -> dict:
        return self._read()

    def receive(self) -> dict:
        while True:
            frame = self._read(idle=True)
            if 'reply' not in frame:
                if not isinstance(frame.get('id'), str):
                    raise ValueError(_ERROR)
                return frame
            with self._lock:
                pending = self._pending.pop(frame['reply'], None)
            if pending is not None:
                pending.put(frame)

    def request(self, body: dict, timeout: float) -> object:
        deadline = monotonic() + timeout
        tag = secrets.token_hex(16)
        pending: Queue[dict] = Queue()
        with self._lock:
            if self._closed or len(self._pending) >= _MAX_PENDING:
                raise RuntimeError(_ERROR)
            self._pending[tag] = pending
        try:
            self.send(dict(body, id=tag))
            frame = pending.get(timeout=max(0., deadline - monotonic()))
            if frame.keys() == {'reply', 'value'}:
                return frame['value']
        except (Empty, OSError, ValueError, TypeError, OverflowError, RecursionError):
            pass
        finally:
            with self._lock:
                self._pending.pop(tag, None)
        raise RuntimeError(_ERROR)
