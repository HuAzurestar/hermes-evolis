"""Static inventory and ratchet identities for production process boundaries."""
from __future__ import annotations

import ast
import hashlib
import io
import subprocess
import zipfile
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath

SOURCE = PurePosixPath('src/evolis')
GATEWAY = SOURCE / 'gateway'
FAMILIES = {
    'http': ('aiohttp', 'http.client', 'http.server', 'httplib', 'httpx', 'requests', 'urllib.request',
             'urllib3', 'uvicorn', 'hypercorn', 'asgiref.wsgi', 'werkzeug.serving', 'asyncio.BaseEventLoop.create_server'),
    'websocket': ('websocket', 'websockets'),
    'socket': ('socket', 'socketserver', '_socket', 'ssl', 'asyncio.open_connection',
               'asyncio.open_unix_connection', 'asyncio.start_server', 'asyncio.start_unix_server'),
    'process': ('subprocess', '_posixsubprocess', 'pty', 'multiprocessing', 'psutil', 'webbrowser',
                'asyncio.create_subprocess_exec', 'asyncio.create_subprocess_shell',
                'concurrent.futures.ProcessPoolExecutor', 'asyncio.subprocess', '_winapi', 'win32process'),
    'native': ('ctypes', 'cffi', 'win32file', 'win32pipe', 'win32event', 'multiprocessing.connection'),
    'state-db': ('sqlite3.connect', 'sqlite3.dbapi2.connect'),
    'stdio': ('sys.stdin', 'sys.stdout', 'sys.__stdin__', 'sys.__stdout__', 'builtins.input'),
    'lock': ('fcntl.flock', 'fcntl.lockf', 'msvcrt.locking'),
    'keychain': ('keyring.get_password', 'keyring.set_password', 'keyring.delete_password'),
    'file-lock': ('filelock.FileLock', 'portalocker.Lock'),
}
PROCESS_NAMES = {
    'fork', 'forkpty', 'system', 'popen', 'posix_spawn', 'posix_spawnp', 'startfile', 'kill', 'killpg',
    'pidfd_open', 'getpgid', 'getsid', 'wait', 'wait3', 'wait4', 'waitid', 'waitpid', 'pipe', 'pipe2',
    'mkfifo', 'setsid', 'setpgid',
}
SAFE_IMPORTS = {
    'http.client.HTTPException', 'http.client.HTTPMessage', 'socket.AddressFamily', 'socket.SocketKind',
    'socket.socket', 'http.server.BaseHTTPRequestHandler', 'subprocess.CompletedProcess',
    'subprocess.CalledProcessError', 'subprocess.SubprocessError', 'subprocess.TimeoutExpired',
    'subprocess.PIPE', 'subprocess.DEVNULL', 'subprocess.STDOUT', 'subprocess.Popen',
}
# BaseHTTPRequestHandler and socket/Popen may be type-only; constructing or
# subclassing them is not. Imported exception/constant names do not do I/O.
TYPE_ONLY_OK = {'http.server.BaseHTTPRequestHandler', 'socket.socket', 'subprocess.Popen'}
HANDLE_TRANSPORTS = {'socket', 'http', 'websocket', 'process', 'native'}
LOADERS = {'builtins.__import__', 'importlib.import_module', 'importlib.util.spec_from_file_location',
           'importlib.machinery.SourceFileLoader', 'importlib.machinery.SourcelessFileLoader',
           'runpy.run_path', 'runpy.run_module', 'builtins.exec', 'builtins.eval'}
INBOUND_METHODS = {'register_hook': 'host-hook', 'register_tool': 'host-hook'}


@dataclass(frozen=True)
class Site:
    path: str
    owner: str
    line: int
    api: str
    transport: str
    kind: str
    anchor: str
    hard: bool = False

    @property
    def frozen(self) -> bool:
        return not self.hard and not PurePosixPath(self.path).is_relative_to(GATEWAY)

    def record(self) -> dict:
        return {**asdict(self), 'gateway_owned': PurePosixPath(self.path).is_relative_to(GATEWAY),
                'current_owner': self.path, 'target_owner': f'gateway/{self.transport}'}

    def key(self) -> str:
        return f'{self.path} | {self.owner} | {self.kind} | {self.api} | {self.anchor}'


def baseline(sites: list[Site]) -> dict[str, str]:
    counts: Counter[str] = Counter()
    result = {}
    for site in sites:
        if site.frozen:
            key = site.key()
            counts[key] += 1
            result[f'{key} #{counts[key]}'] = f'{site.path}:{site.line}: cross_process_io {site.kind} {site.api}'
    return result


def transport(api: str) -> str | None:
    if api.startswith(('os.', 'posix.', 'nt.')):
        member = api.split('.', 1)[1]
        if member in PROCESS_NAMES or member.startswith(('exec', 'spawn')):
            return 'process-probe' if member in {'kill', 'getpgid', 'getsid', 'pidfd_open'} else 'process'
    return next((kind for kind, names in FAMILIES.items() if any(
        api == name or api.startswith(name + '.') for name in names)), None)


def literal(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = literal(node.left), literal(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def nonproduction(value: str) -> bool:
    root = value.lstrip('.').split('.', 1)[0]
    parts = PurePosixPath(value.replace('\\', '/')).parts
    return root.startswith('test_') or root in {'tests', 'scripts', 'conftest'} or bool({'tests', 'scripts'} & set(parts))


def imports(node: ast.Import | ast.ImportFrom):
    for item in node.names:
        if isinstance(node, ast.Import):
            local = item.asname or item.name.split('.', 1)[0]
            yield local, item.name if item.asname else local, item.name
        else:
            qualified = f'{node.module}.{item.name}' if node.module else item.name
            if node.level:
                qualified = '.' * node.level + qualified
            yield item.asname or item.name, qualified, qualified


def names(node: ast.AST, bindings: dict[str, set[str]]) -> set[str]:
    if isinstance(node, ast.Name):
        return bindings.get(node.id, set()) | {f'builtins.{node.id}'}
    if isinstance(node, ast.Attribute):
        return {f'{head}.{node.attr}' for head in names(node.value, bindings)}
    if isinstance(node, ast.Call):
        return call_targets(node, bindings)
    return set()


def call_targets(node: ast.Call, bindings: dict[str, set[str]]) -> set[str]:
    callee = names(node.func, bindings)
    if callee & LOADERS and node.args and (module := literal(node.args[0])):
        return {module}
    if 'builtins.getattr' in callee and len(node.args) >= 2 and (member := literal(node.args[1])):
        return {f'{head}.{member}' for head in names(node.args[0], bindings)}
    if callee & {'contextlib.closing', 'contextlib.aclosing'} and node.args:
        return names(node.args[0], bindings)
    return {api for api in callee if transport(api) in HANDLE_TRANSPORTS}


def assignment_pairs(node):
    if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        yield from ((target.id, node.value) for target in targets if isinstance(target, ast.Name))
    elif isinstance(node, (ast.With, ast.AsyncWith)):
        yield from ((item.optional_vars.id, item.context_expr) for item in node.items
                    if isinstance(item.optional_vars, ast.Name))
    elif isinstance(node, ast.arg) and node.annotation is not None:
        yield node.arg, node.annotation


def fixture_argument(node: ast.Call) -> bool:
    return any(nonproduction(value) for child in ast.walk(node) if (value := literal(child)) is not None)


def bindings_for(tree: ast.Module) -> dict[str, set[str]]:
    """Conservative local alias union, including branches and nested scopes."""
    bindings: dict[str, set[str]] = defaultdict(set)
    assignments = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for local, target, _ in imports(node):
                bindings[local].add(target)
        else:
            assignments.extend(assignment_pairs(node))
    # An assignment chain can be at most this long; cyclic attribute aliases
    # cannot induce an unbounded search. Ignore invented builtin chains.
    for _ in range(len(assignments)):
        changed = False
        for local, value in assignments:
            new = {name for name in names(value, bindings) - bindings[local]
                   if not name.startswith('builtins.') or name in LOADERS | {'builtins.getattr', 'builtins.input'}}
            if new:
                bindings[local].update(new)
                changed = True
        if not changed:
            break
    return bindings


def _identity_text(value: object) -> str:
    """Keep the original 3.14 fingerprint format independent of ast.dump defaults."""
    if isinstance(value, list):
        return '[' + ', '.join(_identity_text(item) for item in value) + ']'
    if not isinstance(value, ast.AST):
        return repr(value)
    fields = []
    for name, child in ast.iter_fields(value):
        # 3.10 prints empty argument lists; 3.15 omits Load and adds is_lazy.
        # Keep contexts and non-default import semantics, not source locations.
        if isinstance(child, list) and not child:
            continue
        if child is None and not (isinstance(value, ast.Constant) and name == 'value'):
            continue
        if isinstance(value, (ast.Import, ast.ImportFrom)) and name == 'is_lazy' and child == 0:
            continue
        fields.append(f'{name}={_identity_text(child)}')
    return f"{type(value).__name__}({', '.join(fields)})"


def fingerprint(node: ast.AST) -> str:
    return hashlib.sha256(_identity_text(node).encode()).hexdigest()


class Visitor(ast.NodeVisitor):
    def __init__(self, path: str, bindings: dict[str, set[str]]):
        self.path = path
        self.bindings = bindings
        self.scope: list[str] = []
        self.sites: list[Site] = []

    def add(self, node, api, kind, channel=None, *, hard=False):
        if channel is not None or (channel := transport(api)) is not None:
            self.sites.append(Site(self.path, '.'.join(self.scope) or '<module>', node.lineno, api,
                                   channel, kind, fingerprint(node), hard))

    def visit_Import(self, node: ast.Import | ast.ImportFrom):
        for _, _, api in imports(node):
            if not api.startswith('.') and nonproduction(api):
                self.add(node, api, 'fixture-reference', 'nonproduction', hard=True)
            elif api not in SAFE_IMPORTS:
                self.add(node, api, 'import')

    def visit_ImportFrom(self, node: ast.ImportFrom):
        self.visit_Import(node)

    def scoped(self, node):
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_FunctionDef = scoped
    visit_AsyncFunctionDef = scoped

    def visit_ClassDef(self, node):
        for base in node.bases:
            for api in sorted(names(base, self.bindings)):
                self.add(base, api, 'subclass')
        self.scoped(node)

    def inspect_loader(self, node, api):
        first = literal(node.args[0]) if node.args else None
        if any(nonproduction(value) for arg in node.args if (value := literal(arg)) is not None):
            self.add(node, api, 'fixture-reference', 'nonproduction', hard=True)
        elif api not in {'builtins.__import__', 'importlib.import_module'} or first is None:
            self.add(node, api, 'dynamic-code', 'dynamic', hard=True)
        elif not first.startswith('.'):
            self.add(node, first, 'dynamic-import')

    def visit_Call(self, node):
        if isinstance(node.func, ast.Attribute) and node.func.attr in INBOUND_METHODS:
            self.add(node, node.func.attr, 'registration', INBOUND_METHODS[node.func.attr])
        for api in sorted(names(node.func, self.bindings)):
            if api in LOADERS:
                self.inspect_loader(node, api)
            elif api.startswith('sys.path.'):
                self.add(node, api, 'dynamic-code', 'dynamic', hard=True)
            elif api not in SAFE_IMPORTS - TYPE_ONLY_OK:
                self.add(node, api, 'call')
                if transport(api) in {'process', 'native'} and fixture_argument(node):
                    self.add(node, api, 'fixture-reference', 'nonproduction', hard=True)
        self.generic_visit(node)

    def visit_Attribute(self, node):
        for api in sorted(names(node, self.bindings)):
            if api in {'sys.stdin', 'sys.stdout', 'sys.__stdin__', 'sys.__stdout__'}:
                self.add(node, api, 'stream')
        self.generic_visit(node)


def scan_source(path: str, tree: ast.Module) -> list[Site]:
    if not PurePosixPath(path).is_relative_to(SOURCE):
        raise ValueError(f'outside production scan root: {path}')
    visitor = Visitor(path, bindings_for(tree))
    visitor.visit(tree)
    return visitor.sites


def archived_sites(root: Path, commit: str) -> list[Site]:
    """Use immutable git objects without checking out or executing the source."""
    result = subprocess.run(  # noqa: S603
        ['git', 'archive', '--format=zip', commit, '--', str(SOURCE)],  # noqa: S607
        cwd=root, capture_output=True, check=True,
    )
    sites = []
    with zipfile.ZipFile(io.BytesIO(result.stdout)) as archive:
        for path in sorted(archive.namelist()):
            if path.endswith('.py'):
                sites.extend(scan_source(path, ast.parse(archive.read(path), path)))
    return sites
