"""Profile-local reverse RPC. The Hermes command socket is never used for callbacks."""

import hmac
import socket
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from threading import BoundedSemaphore, Condition, Event, Lock, Thread
from time import monotonic
from typing import TypeGuard

from .host_callbacks import IO_SECONDS, Connection, Endpoint

__all__ = ['HostChannel', 'HostPeer']

_METHODS = ('inject', 'launch', 'wait', 'result')
_MAX_PEERS = 32
_MAX_ROUTES = 256
_MAX_ROUTE_SIZE = 512
_CALL_SECONDS = 10.
# A native lifecycle wait may span a whole child turn. Never serialize other calls behind it.
_WAIT_SECONDS = 24 * 60 * 60
_RECONNECT = .25
_UNAVAILABLE = 'Host callback unavailable'
_FAILURES = (OSError, ValueError, TypeError, RuntimeError, OverflowError)


def _valid(key: object) -> TypeGuard[str]:
    return (isinstance(key, str) and 0 < len(key) <= _MAX_ROUTE_SIZE
            and all(ch.isprintable() and not ch.isspace() for ch in key))


def _remember(routes: dict[str, None], key: str) -> None:
    routes.pop(key, None)
    routes[key] = None
    if len(routes) > _MAX_ROUTES:
        del routes[next(iter(routes))]


class HostChannel:
    """Daemon end. Last connected authenticated host for an exact route wins."""

    def __init__(self, root: Path):
        self._endpoint = Endpoint(root)
        self._listener: socket.socket | None = None
        self._thread: Thread | None = None
        self._key = ''
        self._lock = Lock()
        self._peers: dict[Connection, dict[str, None] | None] = {}

    def start(self) -> None:
        if self._listener is not None:
            return
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.settimeout(_RECONNECT)
            self._key = self._endpoint.publish(listener)
            self._listener = listener
            self._thread = Thread(target=self._accept, args=(listener,), daemon=True, name='evolis-host-channel')
            self._thread.start()
        except BaseException:
            listener.close()
            self._listener = None
            self._key = ''
            self._endpoint.close()
            raise

    def authorized(self, token: str) -> bool:
        return (isinstance(token, str) and token.isascii() and bool(self._key)
                and hmac.compare_digest(self._key, token) and self._endpoint.current(self._key))

    def close(self) -> None:
        with self._lock:
            listener, self._listener = self._listener, None
            self._key = ''
            peers = tuple(self._peers)
            self._peers.clear()
        if listener is not None:
            listener.close()
        for peer in peers:
            peer.interrupt()
        if self._thread and self._thread.is_alive():
            self._thread.join(IO_SECONDS)
        self._endpoint.close()

    def _accept(self, listener: socket.socket) -> None:
        while listener is self._listener:
            try:
                sock, _ = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with self._lock:
                if self._listener is not listener or len(self._peers) >= _MAX_PEERS:
                    sock.close()
                    continue
                peer = Connection(sock, self._endpoint, self._key)
                self._peers[peer] = None
                Thread(target=self._serve, args=(peer,), daemon=True, name='evolis-host-reader').start()

    def _serve(self, peer: Connection) -> None:
        try:
            peer.authenticate(server=True)
            hello = peer.registration()
            routes = hello.get('routes')
            if (hello.get('id') != 'register' or not isinstance(routes, list)
                    or len(routes) > _MAX_ROUTES or not all(map(_valid, routes))):
                return
            with self._lock:
                if peer not in self._peers:
                    return
                peer.send({'reply': 'register', 'value': True})
                self._peers[peer] = dict.fromkeys(routes)
            while True:
                frame = peer.receive()
                route = frame.get('route')
                if frame.keys() != {'id', 'route'} or not _valid(route):
                    return
                with self._lock:
                    registered = self._peers.get(peer)
                    if registered is None:
                        return
                    _remember(registered, route)
                peer.send({'reply': frame['id'], 'value': True})
        except _FAILURES:
            pass
        finally:
            with self._lock:
                self._peers.pop(peer, None)
            peer.close()

    def available(self) -> bool:
        deadline = monotonic() + IO_SECONDS
        with self._lock:
            peers = [peer for peer, routes in self._peers.items() if routes is not None]
        for peer in reversed(peers):
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            with suppress(RuntimeError):
                if peer.request({'allowed': True}, remaining) is True:
                    return True
        return False

    def call(self, route: str, method: str, params: dict) -> object:
        if not _valid(route) or method not in _METHODS or not isinstance(params, dict):
            raise RuntimeError(_UNAVAILABLE)
        with self._lock:
            chosen = next((peer for peer in reversed(self._peers)
                           if route in (self._peers[peer] or ())), None)
        if chosen is None:
            raise RuntimeError(_UNAVAILABLE)
        timeout = _WAIT_SECONDS if method == 'wait' and params.get('timeout_seconds') is None else _CALL_SECONDS
        return chosen.request({'route': route, 'method': method, 'params': params}, timeout)


class HostPeer:
    """Plugin end. Reconnect and re-register routes only, never reissue calls."""

    def __init__(self, root: Path, callback: Callable[[str, dict], object], allowed: Callable[[], bool]):
        self._endpoint = Endpoint(root)
        self._callback = callback
        self._allowed = allowed
        self._stop = Event()
        self._state = Condition()
        self._thread: Thread | None = None
        self._link: Connection | None = None
        self._routes: dict[str, None] = {}
        self._slots = BoundedSemaphore(32)

    def token(self) -> str:
        try:
            return self._endpoint.token()
        except _FAILURES:
            raise RuntimeError(_UNAVAILABLE) from None

    def start(self) -> None:
        with self._state:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = Thread(target=self._maintain, daemon=True, name='evolis-host-peer')
            self._thread.start()

    def close(self) -> None:
        self._stop.set()
        with self._state:
            if self._link:
                self._link.interrupt()
            self._state.notify_all()
        if self._thread and self._thread.is_alive():
            self._thread.join(IO_SECONDS)

    def route(self, key: str) -> None:
        if not _valid(key):
            raise RuntimeError(_UNAVAILABLE)
        with self._state:
            if self._thread is None:
                _remember(self._routes, key)
                return
            self._state.wait_for(lambda: self._link is not None or self._stop.is_set(), IO_SECONDS)
            link = self._link
            if not link or self._stop.is_set():
                raise RuntimeError(_UNAVAILABLE)
            # Keep the bounded route history in wire order, including across reconnects.
            _remember(self._routes, key)
            if link.request({'route': key}, IO_SECONDS) is not True:
                raise RuntimeError(_UNAVAILABLE)

    def _maintain(self) -> None:
        while not self._stop.is_set():
            with suppress(*_FAILURES):
                self._session(self.token())
            self._stop.wait(_RECONNECT)

    def _session(self, token: str) -> None:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            link = Connection(sock, self._endpoint, token)
            try:
                sock.connect(str(self._endpoint.path))
                link.authenticate(server=False)
                with self._state:
                    if self._stop.is_set():
                        return
                    link.register(list(self._routes))
                    self._link = link
                    self._state.notify_all()
                while not self._stop.is_set():
                    frame = link.receive()
                    if not self._slots.acquire(blocking=False):
                        link.send({'reply': frame['id']})
                        continue
                    Thread(target=self._respond, args=(link, frame), daemon=True, name='evolis-host-callback').start()
            finally:
                link.close()
                with self._state:
                    self._link = None

    def _dispatch(self, frame: dict) -> object:
        if frame.keys() == {'id', 'allowed'} and frame['allowed'] is True:
            return self._allowed() is True
        method, params, route = frame.get('method'), frame.get('params'), frame.get('route')
        if (frame.keys() != {'id', 'route', 'method', 'params'} or method not in _METHODS
                or not isinstance(params, dict) or not _valid(route) or route not in self._routes
                or params.get('route', route) != route or (method == 'inject' and self._allowed() is not True)):
            raise RuntimeError(_UNAVAILABLE)
        return self._callback(method, params)

    def _respond(self, link: Connection, frame: dict) -> None:
        reply = {'reply': frame['id']}
        try:
            # Even exception messages may contain private handles or model output.
            with suppress(Exception):
                if not self._stop.is_set() and link is self._link:
                    reply['value'] = self._dispatch(frame)
            with suppress(*_FAILURES):
                link.send(reply)
        finally:
            self._slots.release()
