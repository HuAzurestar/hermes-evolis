"""Focused production-boundary fixtures; never execute fixture I/O."""
from __future__ import annotations

import ast
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts import architecture_guard as guard
from scripts import cross_process_io as rule

PRODUCTION = 'src/evolis/core/fixture_consumer.py'
GATEWAY = 'src/evolis/gateway/transport.py'


def sites(source: str, path: str = PRODUCTION):
    return rule.scan_source(path, ast.parse(source))


class CrossProcessScannerTests(unittest.TestCase):
    def check_sites(self, found, expected, fields=('kind', 'api')):
        actual = [tuple(getattr(site, field) for field in fields) for site in found]
        if actual != expected:
            locations = [(s.line, s.owner, s.kind, s.api) for s in found]
            self.fail(f'Expected {fields}: {expected!r}; got {actual!r}. Source sites: {locations!r}')

    def test_loader_resolution_is_shared_by_aliases_and_guard(self):
        prefix = 'from importlib import import_module as load\n'
        for args, api in [("'.client', 'http'", 'http.client'),
                          ("package='urllib', name='.request'", 'urllib.request'),
                          ("name='http.client'", 'http.client'),
                          ("'..client', package='http.server'", 'http.client')]:
            with self.subTest(args=args):
                method = 'urlopen' if api == 'urllib.request' else 'HTTPConnection'
                found = sites(prefix + f'lib = load({args})\nlib.{method}(target)')
                self.check_sites(found, [('dynamic-import', api), ('call', f'{api}.{method}')])
        for args in ("'.client', pkg_var", "'.client'", "'.client', package=None", "'..client', 'http'",
                     "'.client', __package__, extra=True", "name='.client', **options", 'name=dynamic'):
            with self.subTest(args=args):
                self.check_sites(sites(prefix + f'load({args})'), [('dynamic-code', True)], ('kind', 'hard'))
        for args in ("'.helper', __package__", "name='.helper', package=__package__", "'evolis.core.query'"):
            self.check_sites(sites(prefix + f'load({args})'), [])
        for args in ("'.helper', package='tests'", "name='scripts.h'", "'.fixture', 'scripts'",
                     "package='tests', name='.helper'", "name='evolis', package='scripts'"):
            with self.subTest(args=args):
                self.check_sites(sites(prefix + f'load({args})', GATEWAY),
                                 [('fixture-reference', True)], ('kind', 'hard'))

    def test_scope_shadowing_and_live_handles_only(self):
        code = '''import subprocess as sp
import socket
def launch():
    result = sp.run(argv)
    result.stdout.strip().splitlines()
    sp.check_output(argv).decode()
    child = sp.Popen(argv)
    def wait():
        child.wait()
    return wait
def exchange(conn: socket.socket):
    reader = conn.makefile('rb')
    data = reader.readline()
    return data.decode()
def unrelated(result, child, data, conn):
    result.append(1); result.get('test'); data.endswith(b'x'); child.wait(); conn.recv(1)
class A:
    def first(self):
        import http.client as lib
        return lib.HTTPConnection(host)
    def second(self, lib):
        return lib.get(1)
def shadow(sp):
    sp.run(1)
'''
        self.check_sites([s for s in sites(code) if s.kind == 'call'], [
            ('launch', 'subprocess.run'), ('launch', 'subprocess.check_output'),
            ('launch', 'subprocess.Popen'), ('launch.wait', 'subprocess.Popen.wait'),
            ('exchange', 'socket.socket.makefile'), ('exchange', 'socket.socket.makefile.readline'),
            ('A.first', 'http.client.HTTPConnection'),
        ], ('owner', 'api'))

    def test_default_loader_aliases_use_the_enclosing_scope(self):
        code = '''from importlib import import_module as load
def first(loader=load):
    loader('.helper', package='scripts')
def second(*, load=load):
    load(name='.fixture', package='tests')
def unrelated(load):
    load('.fixture', package='tests')
class C:
    from importlib import import_module as local
    def method(self, loader=local):
        loader('.fixture', package='scripts')
def forward(fn):
    sink(loader=fn)
def sink(loader):
    loader(name='.helper', package='tests')
forward(load)
'''
        self.check_sites(sites(code, GATEWAY), [(name, 'fixture-reference', True)
                                               for name in ('first', 'second', 'C.method', 'sink')],
                         ('owner', 'kind', 'hard'))

    def test_scoped_reader_handoff_and_comprehension_shadowing(self):
        code = '''import socket
from importlib import import_module as load
def read(stream):
    return stream.readline().decode()
def unrelated(stream):
    return stream.readline().strip()
def relay():
    [load('innocent') for load in callbacks]
    load('.client', package='http')
    with socket.socket() as conn, conn.makefile('rb') as reader:
        return read(stream=reader)
def shadow(__package__):
    load('.helper', __package__)
'''
        found = sites(code)
        self.check_sites([s for s in found if 'readline' in s.api],
                         [('read', 'socket.socket.makefile.readline')], ('owner', 'api'))
        self.check_sites([s for s in found if s.kind == 'dynamic-import'], [('relay', 'http.client')], ('owner', 'api'))
        self.check_sites([s for s in found if s.hard], [('shadow', 'dynamic-code')], ('owner', 'kind'))

    def test_event_loop_factories_and_bound_methods(self):
        for getter in ('get_running_loop', 'get_event_loop'):
            for method in ('create_connection', 'create_server', 'create_unix_connection',
                           'create_unix_server', 'subprocess_exec', 'subprocess_shell'):
                with self.subTest(getter=getter, method=method):
                    code = (f'from asyncio import {getter} as current\nloop = current()\n'
                            f'execute = loop.{method}\nexecute(arg)\ncurrent().{method}(arg)\nloop.time()')
                    family = 'process' if method.startswith('subprocess') else 'socket'
                    self.check_sites(sites(code), [(f'asyncio.BaseEventLoop.{method}', family)] * 2,
                                     ('api', 'transport'))

    def test_platform_keychain_factory_and_direct_backend(self):
        code = '''def factory():
    from keyring.backends.macOS import Keyring as Backend
    return Backend()
def use():
    backend = factory()
    backend.get_password(service, user)
    backend.set_password(service, user, value)
    backend.delete_password(service, user)
def unrelated(backend):
    backend.get_password()
'''
        backend = 'keyring.backends.macOS.Keyring'
        self.check_sites([s for s in sites(code) if s.transport == 'keychain'],
                         [('import', backend), ('call', backend), ('call', backend + '.get_password'),
                          ('call', backend + '.set_password'), ('call', backend + '.delete_password')])

    def test_frozen_fingerprints_across_python_versions(self):
        # Fixed 3.14 digests, deliberately not computed with the running ast.dump.
        examples = {
            'import socket': '9df267ed6eef4f61eaaffaebdf9ac9fe93bcf6d1aab9647b1fd045430624c91e',
            'from socket import socket as S': 'c9b643e1c1586b10214e6d5f6e388cbec4b8d798a1dc7a795e2d39e71eeb4351',
            'conn.close()': '759eb52279aa531fad4b065ef78d1d1083bfea97ddc3dcd94a327a1e233be6c6',
            'client.send([], timeout=None, **options)':
                '7bee2c212e7f300dd93ec7c02fddf3ffdd69d9e9289708e87eb2bc76bc472c34',
        }
        for source, expected in examples.items():
            with self.subTest(source=source):
                stmt = ast.parse(source).body[0]
                self.assertEqual(rule.fingerprint(stmt.value if isinstance(stmt, ast.Expr) else stmt), expected)

    def test_context_and_nondefault_import_semantics_are_not_erased(self):
        self.assertNotEqual(rule.fingerprint(ast.Name(id='x', ctx=ast.Load())),
                            rule.fingerprint(ast.Name(id='x', ctx=ast.Store())))
        if 'is_lazy' in ast.Import._fields:
            self.assertNotEqual(sites('lazy import socket')[0].anchor, sites('import socket')[0].anchor)

    def test_alias_calls_wrappers_and_process_probe(self):
        code = ('import os as platform\nfrom subprocess import run as spawn\n'
                'from asyncio import start_unix_server as listen\n'
                'def helper(pid):\n    check = getattr(platform, "kill")\n'
                '    check(pid, 0)\n    spawn(["git", "status"])\n    listen(None, "socket")\n')
        actual = {(site.owner, site.api) for site in sites(code) if site.kind == 'call'}
        self.assertEqual(actual, {('helper', 'os.kill'), ('helper', 'subprocess.run'),
                                  ('helper', 'asyncio.start_unix_server')})

    def test_handles_dynamic_import_read_only_db_and_types(self):
        code = ('from http import HTTPStatus\nfrom subprocess import TimeoutExpired\n'
                'from socket import socket as Socket\nfrom sqlite3 import connect as db\n'
                'def read(conn: Socket):\n    conn.recv(4)\n    db("file:state.db?mode=ro", uri=True)\n'
                '    __import__("http" + "x").get("https://example.invalid")\n')
        actual = {(site.kind, site.api) for site in sites(code)}
        self.assertEqual(actual, {('import', 'sqlite3.connect'), ('call', 'sqlite3.connect'),
                                  ('call', 'socket.socket.recv'), ('dynamic-import', 'httpx'),
                                  ('call', 'httpx.get')})

    def test_duplicate_insertion_and_exact_identity(self):
        head = 'from os import kill\ndef probe(pid):\n'
        old = rule.baseline(sites(head + '    kill(pid, 0)\n'))
        moved_line = rule.baseline(sites('\n' + head + '    kill(pid, 0)\n'))
        self.assertEqual(old.keys(), moved_line.keys())
        added = rule.baseline(sites(head + '    kill(pid, 0)\n    kill(pid, 0)\n'))
        self.assertEqual(len(added.keys() - old.keys()), 1)
        changed = rule.baseline(sites(head + '    kill(pid, 1)\n'))
        self.assertEqual(len(changed.keys() - old.keys()), 1)
        self.assertFalse(rule.baseline(sites(head + '    kill(pid, 0)\n', GATEWAY)))
        self.assertTrue(rule.baseline(sites(head + '    kill(pid, 0)\n', GATEWAY.replace('gateway', 'gateway_copy'))))

    def test_nonproduction_and_dynamic_loaders_are_hard_even_in_gateway(self):
        for code in ('from tests.fixtures import run', 'from scripts import helper',
                     '__import__("tests" + ".fixtures")', 'from runpy import run_path\nrun_path("tests/helper.py")',
                     'from subprocess import run\nrun(["python", "scripts/helper.py"])',
                     'from importlib import import_module\nimport_module(name)'):
            with self.subTest(code=code):
                self.assertTrue(any(site.hard for site in sites(code, GATEWAY)))


class CrossProcessGateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.put('src/evolis/__init__.py', '"""Production package."""\n')
        self.put('.importlinter', (guard.ROOT / '.importlinter').read_text().split('ignore_imports =')[0])
        for script in ('architecture_guard.py', 'cross_process_io.py'):
            destination = self.root / 'scripts' / script
            destination.parent.mkdir(exist_ok=True)
            shutil.copyfile(guard.ROOT / 'scripts' / script, destination)
        self.git('init', '-q')

    def put(self, path: str, content: str):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding='utf-8')

    def git(self, *args: str):
        return subprocess.check_output(  # noqa: S603
            ['git', *args], cwd=self.root, text=True,  # noqa: S607
        ).strip()

    def commit(self):
        self.git('add', '.')
        self.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'fixture')
        return self.git('rev-parse', 'HEAD')

    def freeze(self, *, legacy=False):
        baseline = guard.scan(self.root).baseline()
        if legacy:
            del baseline['cross_process_io']
        self.put(guard.BASELINE, json.dumps(baseline))

    def run_guard(self, *args: str):
        return subprocess.run(  # noqa: S603
            [sys.executable, 'scripts/architecture_guard.py', *args], cwd=self.root,
            text=True, capture_output=True, check=False,
        )

    def assert_gate(self, expected: int, message: str, *args: str):
        run = self.run_guard(*args)
        self.assertEqual(run.returncode, expected, run.stderr)
        self.assertIn(message, run.stderr if expected else run.stdout)

    def test_only_fixture_files_outside_source_are_ignored(self):
        dangerous = 'import subprocess\nsubprocess.run(["fixture"])\n'
        self.put('tests/fixture_helper.py', dangerous)
        self.put('scripts/fixture_helper.py', dangerous)
        self.put(GATEWAY, dangerous)
        self.freeze()
        self.assert_gate(0, 'Architecture OK')
        self.put(PRODUCTION, 'from tests import fixture_helper\nfixture_helper.run()\n')
        self.freeze()
        self.assert_gate(1, 'cross_process_io fixture-reference tests.fixture_helper')
        self.put(PRODUCTION, 'from scripts import fixture_helper\n')
        self.assert_gate(1, 'cross_process_io fixture-reference scripts.fixture_helper')
        self.put(PRODUCTION, dangerous)
        self.assert_gate(1, 'cross_process_io call subprocess.run')

    def test_relative_and_keyword_loader_gate(self):
        prefix = 'from importlib import import_module\n__all__ = []\n'
        self.put(PRODUCTION, prefix + "import_module('.helper', __package__)\n")
        self.freeze()
        self.assert_gate(0, 'Architecture OK')
        for args, message in [("'.fixture_helper', package='tests'", 'fixture-reference'),
                              ("name='.fixture_helper', package='scripts'", 'fixture-reference'),
                              ("'.client', 'http'", 'dynamic-import http.client'),
                              ("'.request', package='urllib'", 'dynamic-import urllib.request'),
                              ("'.client', pkg_var", 'dynamic-code')]:
            with self.subTest(args=args):
                self.put(PRODUCTION, prefix + f'import_module({args})\n')
                self.assert_gate(1, f'cross_process_io {message}')

    def test_recursive_handle_growth_cannot_hang_or_silently_pass(self):
        self.freeze()
        self.put(PRODUCTION, 'import socket\ndef relay(conn): relay(conn.makefile())\nrelay(socket.socket())')
        self.assert_gate(1, 'cross_process_io recursive handle propagation did not converge')

    def test_new_keychain_and_event_loop_calls_cannot_buy_baseline_slots(self):
        self.put(PRODUCTION, '__all__ = []\n')
        self.freeze()
        old = self.commit()
        self.put(PRODUCTION, '''import asyncio
import keyring
__all__ = []
keyring.get_password(service, user)
asyncio.get_running_loop().create_server(factory)
''')
        self.assert_gate(1, 'cross_process_io call keyring.get_password', '--base-ref', old)
        self.assert_gate(1, 'cross_process_io call asyncio.BaseEventLoop.create_server', '--base-ref', old)
        self.freeze()
        self.assert_gate(1, 'cross_process_io: new baseline entry', '--base-ref', old)

    def test_bootstrap_from_trusted_source_and_nonrenewable_prune(self):
        original = 'from os import kill\nkill(1, 0)\n'
        self.put(PRODUCTION, original)
        self.freeze(legacy=True)
        old = self.commit()
        self.freeze()
        self.assert_gate(0, 'Architecture OK', '--base-ref', old)
        self.put(PRODUCTION, original + 'kill(2, 0)\n')
        self.assert_gate(1, 'cross_process_io call os.kill')
        self.freeze()
        self.assert_gate(0, 'Architecture OK')
        self.assert_gate(1, 'cross_process_io: new baseline entry', '--base-ref', old)
        self.put(PRODUCTION, '')
        self.assert_gate(1, 'cross_process_io: remove stale baseline entry')
        self.freeze()
        pruned = self.commit()
        self.assert_gate(0, 'Architecture OK', '--base-ref', old)
        self.put(PRODUCTION, original)
        self.freeze()
        self.assert_gate(1, 'cross_process_io: new baseline entry', '--base-ref', pruned)
