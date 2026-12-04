"""Lifecycle for a disposable Tailscale Serve preview."""

from contextlib import ExitStack, contextmanager
from ipaddress import ip_address, ip_network
import json
import os
from pathlib import Path
import signal
import ssl
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
import time
from urllib.parse import urlsplit

from ...adapters.hermes.child_env import generic_child_env


def _json(*args):
    return json.loads(subprocess.check_output(['tailscale', *args], text=True, timeout=5, env=generic_child_env()))


def _configs(config):
    yield config
    for child in (config.get('Foreground') or {}).values():
        yield from _configs(child)


def _node(public_origin):
    origin = urlsplit(public_origin)
    port = origin.port
    if origin.scheme != 'https' or port in (None, 443) or origin.path or origin.query or origin.fragment:
        raise ValueError('choose an HTTPS tailnet origin with a dedicated port other than 443')
    status = _json('status', '--json')
    hostname = (status.get('Self', {}).get('DNSName') or '').rstrip('.')
    if not hostname or status.get('BackendState') != 'Running' or origin.netloc != f'{hostname}:{port}':
        raise ValueError('public origin must name this running Tailscale node')
    for config in _configs(_json('serve', 'status', '--json')):
        if str(port) in (config.get('TCP') or {}) or any(
            host.endswith(f':{port}') for host in (config.get('Web') or {})
        ):
            raise ValueError(f'Tailscale HTTPS port {port} already has a mapping')
    return status['Self'], origin, port


@contextmanager
def tailscale_mapping(public_origin, base_path, socket_path):
    _, origin, port = _node(public_origin)
    target = f'unix:{socket_path}'
    mount = base_path or '/'
    # Foreground mapping is tied to this CLI connection, not a persistent --bg edit.
    with subprocess.Popen(['tailscale', 'serve', f'--https={port}', '--set-path', mount, target],
                          stdin=subprocess.DEVNULL, stdout=2, start_new_session=True, env=generic_child_env()) as process:
        try:
            deadline = time.monotonic() + 10
            while process.poll() is None and time.monotonic() < deadline:
                for config in _configs(_json('serve', 'status', '--json')):
                    handlers = ((config.get('Web') or {}).get(origin.netloc) or {}).get('Handlers') or {}
                    if (handlers.get(mount) or {}).get('Proxy') == target:
                        yield
                        return
                time.sleep(0.15)
            raise ValueError('Tailscale Serve did not confirm the dedicated preview mapping')
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


@contextmanager
def preview_shutdown_signal():
    def stop(_signum, _frame):
        raise KeyboardInterrupt

    original = signal.signal(signal.SIGTERM, stop)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, original)


def load_preview_config(path):
    payload = json.loads(Path(path).expanduser().read_text(encoding='utf-8'))
    keys = {'public_origin', 'base_path', 'allow_tailscale_users', 'tailscale_serve', 'tailscale_direct'}
    if not isinstance(payload, dict) or set(payload) - keys:
        raise ValueError('preview config has an invalid shape or unknown keys')
    for key in ('public_origin', 'base_path'):
        if key in payload and not isinstance(payload[key], str):
            raise ValueError(f'preview config {key} must be a string')
    users = payload.get('allow_tailscale_users', [])
    if not isinstance(users, list) or any(not isinstance(user, str) for user in users):
        raise ValueError('preview config allow_tailscale_users must be a list of login strings')
    for key in ('tailscale_serve', 'tailscale_direct'):
        if key in payload and not isinstance(payload[key], bool):
            raise ValueError(f'preview config {key} must be a boolean')
    return payload


def ensure_fixture_root(path, *protected_roots, scratch=None):
    root = Path(path).expanduser().resolve(strict=True)
    if not root.is_dir():
        raise ValueError('preview Profile root is not a directory')
    scratch = Path(scratch).absolute() if scratch is not None else None
    in_scratch = scratch is not None and root != scratch and root.is_relative_to(scratch)
    for path in protected_roots:
        protected = Path(path).expanduser().resolve()
        if root == protected or protected.is_relative_to(root) or (root.is_relative_to(protected) and not in_scratch):
            raise ValueError('remote preview requires a disposable Profile outside the Hermes data root')
    if any(path.is_symlink() for path in root.rglob('*')):
        raise ValueError('preview Profile must not contain symbolic links')
    if (root / '.env').exists() or (root / 'auth.json').exists():
        raise ValueError('remote preview may not use a Profile with credentials')
    return root


def emit_receipt(local_url, public_url):
    print(json.dumps({'local_url': local_url, 'public_url': public_url, 'pid': os.getpid(),
                      'cleanup': {'signal': 'SIGTERM', 'pid': os.getpid(),
                                  'foreground': 'Ctrl-C'}}), flush=True)


_TAILNET_V4 = ip_network('100.64.0.0/10')


def _tailnet_login(peer):
    try:
        address = ip_address(peer[0])
        if address not in _TAILNET_V4:
            return None
        identity = _json('whois', '--json', str(address))
        node = identity['Node']
        if node.get('Tags') or f'{address}/32' not in node['Addresses']:
            return None
        login = identity['UserProfile']['LoginName']
        return login if isinstance(login, str) else None
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        return None


def _direct_backend(origin, stack):
    node, parsed, _ = _node(origin)
    addresses = [ip_address(ip) for ip in node['TailscaleIPs']]
    address = next((ip for ip in addresses if ip in _TAILNET_V4), None)
    if address is None:
        raise ValueError('direct preview requires a Tailscale IPv4 interface')
    path = Path(stack.enter_context(TemporaryDirectory(prefix='ev-cert-')))
    cert, key = path / 'cert.pem', path / 'key.pem'
    subprocess.run(['tailscale', 'cert', '--cert-file', str(cert), '--key-file', str(key), parsed.hostname],
                   check=True, stdout=2, timeout=45, env=generic_child_env())
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key)
    key.unlink()
    return str(address), context, _tailnet_login


def serve_remote_preview(root, port, origin, base, users, *, direct=False):
    from .dashboard import DashboardServer, RemotePreviewServer

    with preview_shutdown_signal(), ExitStack() as stack:
        backend = _direct_backend(origin, stack) if direct else None
        remote = stack.enter_context(RemotePreviewServer(data_root=root, public_origin=origin,
                                                          identity=users, path_prefix=base, direct=backend))
        if backend is None:
            stack.enter_context(tailscale_mapping(origin, base, remote.socket_path))
        local = stack.enter_context(DashboardServer(port, root, platform_preview=True))
        worker = Thread(target=local.serve_forever, daemon=True)
        worker.start()
        stack.callback(worker.join)
        stack.callback(local.shutdown)
        emit_receipt(local.url + '/runs', remote.url)
        remote.serve_forever()
