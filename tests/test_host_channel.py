"""Isolated native Unix callback transport, including a relocated plugin peer."""

import importlib
import os
import socket
import stat
import struct
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from types import ModuleType
from unittest.mock import patch

import evolis.gateway.host_channel as transport
from evolis.gateway.host_callbacks import Connection, Endpoint
from evolis.gateway.host_channel import HostChannel, HostPeer


def check(condition):
    if not condition:
        raise AssertionError('Host transport invariant failed')


def equal(actual, expected):
    if actual != expected:
        raise AssertionError(f'Expected {expected!r}, got {actual!r}')


@contextmanager
def fails(error, *, redacted=None):
    try:
        yield
    except error as exc:
        if redacted:
            check(redacted not in str(exc))
    else:
        raise AssertionError(f'Expected {error.__name__}')


def _echo(method, params):
    return [method, params]


@unittest.skipUnless(sys.platform in {'darwin', 'linux'}, 'requires kernel Unix peer credentials')
class HostChannelTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.directory = self.root / 'evolis' / 'daemon'
        self.directory.mkdir(mode=0o700, parents=True)
        self.key = self.directory / 'h.key'
        self.path = self.directory / 'h.sock'
        self.channel = HostChannel(self.root)
        self.addCleanup(self.channel.close)

    def peer(self, callback=_echo, allowed=lambda: True, factory=HostPeer):
        peer = factory(self.root, callback, allowed)
        self.addCleanup(peer.close)
        return peer

    def wait_ready(self):
        deadline = monotonic() + 4
        while not self.channel.available():
            if monotonic() >= deadline:
                self.fail('Host failed to connect')
            sleep(.01)

    def test_private_capability_before_registration_rotation_and_cleanup(self):
        peer = self.peer()
        self.channel.start()
        token = peer.token()
        check(self.channel.authorized(token))
        check(not self.channel.available())
        for path in (self.key, self.path):
            equal(stat.S_IMODE(path.lstat().st_mode), 0o600)
            equal(path.lstat().st_uid, os.getuid())
        check(stat.S_ISSOCK(self.path.lstat().st_mode))
        for invalid in ('', 'á', token[:-1]):
            check(not self.channel.authorized(invalid))
        with fails(OSError):
            HostChannel(self.root).start()
        check(self.channel.authorized(token))
        self.channel.close()
        check(not self.key.exists())
        check(not self.path.exists())
        check(not self.channel.authorized(token))
        with fails(RuntimeError):
            peer.token()
        self.channel.start()
        check(not self.channel.authorized(token))
        check(self.channel.authorized(peer.token()))

    def test_relocated_plugin_round_trip_and_live_consent(self):
        self.channel.start()
        package = ModuleType('isolated_gateway')
        package.__path__ = [str(Path(transport.__file__).parent)]
        consent = Event()
        with patch.dict(sys.modules, {package.__name__: package}):
            relocated = importlib.import_module('isolated_gateway.host_channel')
            peer = self.peer(allowed=consent.is_set, factory=relocated.HostPeer)
            peer.start()
            peer.route('r')
            check(not self.channel.available())
            with fails(RuntimeError):
                self.channel.call('r', 'inject', {})
            consent.set()
            check(self.channel.available())
            for method in ('inject', 'launch', 'wait', 'result'):
                data = {'text': '你好', 'values': [None, True, 1]}
                equal(self.channel.call('r', method, data), [method, data])
            consent.clear()
            check(not self.channel.available())
            equal(self.channel.call('r', 'result', {}), ['result', {}])
            peer.close()

    def test_exact_route_newest_connection_and_no_fallback(self):
        self.channel.start()
        old = self.peer()
        old.start()
        old.route('a')
        old.route('b')
        seen = []

        def callback(method, params):
            seen.append((method, params))
            return False

        latest = self.peer(callback)
        latest.start()
        latest.route('a')
        old.route('a')
        check(self.channel.call('a', 'inject', {}) is False)
        equal(self.channel.call('b', 'inject', {}), ['inject', {}])
        for route, method in [('c', 'inject'), ('a', 'unknown'), ('', 'wait'), ('a\x00', 'result')]:
            with fails(RuntimeError):
                self.channel.call(route, method, {})
        equal(seen, [('inject', {})])

    def test_reconnect_restores_routes_not_requests(self):
        received = []
        peer = self.peer(lambda method, params: received.append((method, params)))
        peer.route('s')
        peer.start()
        self.channel.start()
        self.wait_ready()
        check(self.channel.call('s', 'launch', {}) is None)
        self.channel.close()
        self.channel.start()
        self.wait_ready()
        check(self.channel.call('s', 'result', {}) is None)
        equal(received, [('launch', {}), ('result', {})])

    def test_blocked_wait_does_not_block_injection_or_its_ack(self):
        waiting, release = Event(), Event()

        def callback(method, params):
            if method == 'wait':
                waiting.set()
                return release.wait(4)
            return params['accepted']

        self.channel.start()
        peer = self.peer(callback)
        peer.start()
        peer.route('s')
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(self.channel.call, 's', 'wait', {})
            try:
                check(waiting.wait(2))
                check(self.channel.call('s', 'inject', {'accepted': False}) is False)
                check(self.channel.call('s', 'inject', {'accepted': True}) is True)
                check(not pending.done())
            finally:
                release.set()
            check(pending.result(timeout=2) is True)

    def test_deadline_no_retry_and_late_reply_cannot_ack_another_request(self):
        release, done = Event(), Event()
        self.addCleanup(release.set)
        calls = []

        def callback(method, params):
            calls.append(method)
            if method == 'launch':
                release.wait(4)
                done.set()
                return True
            return params['accepted']

        self.channel.start()
        peer = self.peer(callback)
        peer.start()
        peer.route('s')
        with patch.object(transport, '_CALL_SECONDS', .2), fails(RuntimeError):
            self.channel.call('s', 'launch', {})
        release.set()
        check(done.wait(2))
        check(self.channel.call('s', 'inject', {'accepted': False}) is False)
        equal(calls, ['launch', 'inject'])

    def test_bounded_frames_and_redacted_callback_errors(self):
        calls = []
        self.channel.start()

        def callback(method, params):
            calls.append(method)
            if method == 'result':
                return 'x' * (1024 * 1024)
            raise ValueError(params['private'])

        peer = self.peer(callback)
        peer.start()
        peer.route('s')
        with fails(RuntimeError):
            self.channel.call('s', 'inject', {'oversize': 'x' * (1024 * 1024)})
        with fails(RuntimeError):
            self.channel.call('s', 'result', {})
        with fails(RuntimeError, redacted=peer.token()):
            self.channel.call('s', 'launch', {'private': peer.token()})
        equal(calls, ['result', 'launch'])
        check(self.channel.available())

    def test_reject_unauthenticated_or_invalid_frames(self):
        self.channel.start()
        for data in (struct.pack('!I', 2**32 - 1), struct.pack('!I', 2) + b'{}'):
            with socket.socket(socket.AF_UNIX) as sock:
                sock.settimeout(2)
                sock.connect(str(self.path))
                sock.sendall(data)
                challenge = sock.recv(512)
                check(self.peer().token().encode() not in challenge)
                equal(sock.recv(1), b'')
        check(not self.channel.available())

    def test_peer_verification_rejects_both_ends(self):
        self.channel.start()
        peer = self.peer()
        for server in (True, False):
            with socket.socket(socket.AF_UNIX) as sock:
                sock.connect(str(self.path))
                conn = Connection(sock, Endpoint(self.root), peer.token())
                with patch('evolis.gateway.host_callbacks.verify_uid', side_effect=PermissionError), \
                        fails(PermissionError):
                    conn.authenticate(server=server)

    def test_directory_redirection_or_insecure_modes_fail_closed(self):
        self.directory.chmod(0o755)
        with fails(PermissionError):
            self.channel.start()
        self.directory.chmod(0o700)
        alias = self.root / 'alias'
        alias.symlink_to(self.root, target_is_directory=True)
        with fails(PermissionError):
            HostChannel(alias).start()
        check(not self.key.exists())
        check(not self.path.exists())

    def test_token_revoked_on_mode_link_and_socket_replacement(self):
        self.channel.start()
        peer = self.peer()
        token = peer.token()
        self.key.chmod(0o644)
        check(not self.channel.authorized(token))
        with fails(RuntimeError):
            peer.token()
        self.key.chmod(0o600)
        alias = self.directory / 'alias'
        os.link(self.key, alias)
        check(not self.channel.authorized(token))
        alias.unlink()
        self.path.rename(alias)
        with socket.socket(socket.AF_UNIX) as replacement:
            replacement.bind(str(self.path))
            self.path.chmod(0o600)
            check(not self.channel.authorized(token))
            self.channel.close()
            check(self.path.exists())

    def test_do_not_follow_or_overwrite_foreign_paths(self):
        target = self.directory / 'target'
        target.write_text('untouched')
        for path in (self.key, self.path):
            path.symlink_to(target)
            with fails(OSError):
                self.channel.start()
            check(path.is_symlink())
            equal(target.read_text(), 'untouched')
            path.unlink()

    def test_uncertain_disconnect_unblocks_call_without_replay(self):
        started, release = Event(), Event()
        calls = []

        def callback(method, params):
            calls.append((method, params))
            started.set()
            return release.wait(4)

        self.channel.start()
        peer = self.peer(callback)
        peer.start()
        peer.route('s')
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(self.channel.call, 's', 'launch', {})
            try:
                check(started.wait(2))
                self.channel.close()
                with fails(RuntimeError):
                    pending.result(timeout=2)
                self.channel.start()
                self.wait_ready()
            finally:
                release.set()
        equal(calls, [('launch', {})])

    def test_mismatched_nested_route_is_not_forwarded(self):
        calls = []
        self.channel.start()
        peer = self.peer(lambda method, params: calls.append((method, params)))
        peer.start()
        peer.route('a')
        with fails(RuntimeError):
            self.channel.call('a', 'inject', {'route': 'b'})
        equal(calls, [])
