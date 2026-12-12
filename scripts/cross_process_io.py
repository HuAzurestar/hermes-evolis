"""Static inventory and ratchet identities for production process boundaries."""
from __future__ import annotations

import ast
import hashlib
import io
import subprocess
import zipfile
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from importlib.util import resolve_name
from pathlib import Path, PurePosixPath

SOURCE = PurePosixPath('src/evolis')
GATEWAY = SOURCE / 'gateway'
FAMILIES = {
    'http': ('aiohttp', 'http.client', 'http.server', 'httplib', 'httpx', 'requests', 'urllib.request',
             'urllib3', 'uvicorn', 'hypercorn', 'asgiref.wsgi', 'werkzeug.serving'),
    'websocket': ('websocket', 'websockets'),
    'socket': ('socket', 'socketserver', '_socket', 'ssl', 'asyncio.open_connection',
               'asyncio.open_unix_connection', 'asyncio.start_server', 'asyncio.start_unix_server',
               'asyncio.BaseEventLoop.create_connection', 'asyncio.BaseEventLoop.create_server',
               'asyncio.BaseEventLoop.create_unix_connection', 'asyncio.BaseEventLoop.create_unix_server'),
    'process': ('subprocess', '_posixsubprocess', 'pty', 'multiprocessing', 'psutil', 'webbrowser',
                'asyncio.create_subprocess_exec', 'asyncio.create_subprocess_shell',
                'asyncio.BaseEventLoop.subprocess_exec', 'asyncio.BaseEventLoop.subprocess_shell',
                'concurrent.futures.ProcessPoolExecutor', 'asyncio.subprocess', '_winapi', 'win32process'),
    'native': ('ctypes', 'cffi', 'win32file', 'win32pipe', 'win32event', 'multiprocessing.connection'),
    'state-db': ('sqlite3.connect', 'sqlite3.dbapi2.connect'),
    'stdio': ('sys.stdin', 'sys.stdout', 'sys.__stdin__', 'sys.__stdout__', 'builtins.input'),
    'lock': ('fcntl.flock', 'fcntl.lockf', 'msvcrt.locking'),
    'keychain': ('keyring',),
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
LOOP_GETTERS = {'asyncio.get_running_loop', 'asyncio.get_event_loop', 'asyncio.new_event_loop',
                'asyncio.events.get_running_loop', 'asyncio.events.get_event_loop'}
# Propagate live handles, not CompletedProcess, read buffers or credentials.
HANDLE_FACTORIES = {
    'socket.socket', 'socket.create_connection', 'socket.create_server', 'socket.fromfd',
    'ssl.SSLContext', 'ssl.create_default_context', 'ssl.wrap_socket', 'subprocess.Popen',
    'asyncio.create_subprocess_exec', 'asyncio.create_subprocess_shell', 'os.popen',
    'http.client.HTTPConnection', 'http.client.HTTPSConnection', 'http.server.HTTPServer',
    'urllib.request.urlopen', 'urllib.request.build_opener', 'requests.Session', 'requests.session',
    'httpx.Client', 'httpx.AsyncClient', 'aiohttp.ClientSession', 'uvicorn.Server',
    'ctypes.CDLL', 'ctypes.WinDLL', 'multiprocessing.Process', 'keyring.get_keyring',
}
VALUE_ATTRIBUTES = {'headers', 'path', 'requestline', 'command', 'client_address', 'request_version'}
GETATTR_MIN_ARGS = 2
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
    return (root.startswith('test_') or root in {'tests', 'scripts', 'conftest'}
            or bool({'tests', 'scripts'} & set(parts)))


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


def loader_module(node: ast.Call, api: str, bindings: dict[str, set[str]]) -> str | None:
    """Bind literal import arguments without executing a loader."""
    params = ('name', 'package') if api == 'importlib.import_module' else ('name',)
    if len(node.args) > len(params) or api not in {'importlib.import_module', 'builtins.__import__'}:
        return None
    args: dict[str, ast.expr] = dict(zip(params, node.args, strict=False))
    for kw in node.keywords:
        if kw.arg is None or kw.arg not in params or kw.arg in args:
            return None
        args[kw.arg] = kw.value
    name = literal(args['name']) if 'name' in args else None
    if not name:
        return None
    if not name.startswith('.') and 'package' not in args:
        return name
    return resolve_module(name, args.get('package'), bindings)


def resolve_module(name, package, bindings):
    if isinstance(package, ast.Name) and package.id == '__package__':
        parent = next(iter(bindings.get('<package>', ())), None) if '__package__' not in bindings else None
    else:
        parent = literal(package) if package is not None else None
    if not parent or not all(part.isidentifier() for part in parent.split('.')):
        return None
    try:
        return resolve_name(name, parent)
    except ImportError:
        return None


def names(node: ast.AST, bindings: dict[str, set[str]]) -> set[str]:
    if isinstance(node, ast.Name):
        return bindings.get(node.id, set()) | {f'builtins.{node.id}'}
    if isinstance(node, ast.Attribute):
        return {f'{head}.{node.attr}' for head in names(node.value, bindings)
                if not (head == 'http.server.BaseHTTPRequestHandler' and node.attr in VALUE_ATTRIBUTES)}
    if isinstance(node, ast.Await):
        return names(node.value, bindings)
    if isinstance(node, ast.Call):
        return call_targets(node, bindings)
    return set()


def live_handle(api: str) -> bool:
    family = transport(api)
    if api.startswith('keyring.backends.'):
        return api.endswith(('Keyring', 'KeyRing'))
    return (api in HANDLE_FACTORIES or (family == 'socket' and api.endswith(('.makefile', '.wrap_socket')))
            or (family == 'http' and api.endswith('.getresponse'))
            or (family == 'websocket' and api.endswith(('.connect', '.create_connection', '.WebSocket'))))


def call_targets(node: ast.Call, bindings: dict[str, set[str]]) -> set[str]:
    callee = names(node.func, bindings)
    targets = {module for api in callee & LOADERS if (module := loader_module(node, api, bindings))}
    if callee & LOOP_GETTERS:
        targets.add('asyncio.BaseEventLoop')
    if 'builtins.getattr' in callee and len(node.args) >= GETATTR_MIN_ARGS and (member := literal(node.args[1])):
        targets.update(f'{head}.{member}' for head in names(node.args[0], bindings))
    if callee & {'contextlib.closing', 'contextlib.aclosing'} and node.args:
        targets.update(names(node.args[0], bindings))
    targets.update(api.removeprefix('<factory>') for api in callee if api.startswith('<factory>') or live_handle(api))
    return targets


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


COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda, *COMPREHENSIONS)


def local_nodes(tree):
    pending = list(ast.iter_child_nodes(tree))
    while pending:
        node = pending.pop()
        yield node
        if not isinstance(node, SCOPES):
            pending.extend(ast.iter_child_nodes(node))


def local_names(node):
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
        yield node.id
    elif isinstance(node, ast.arg):
        yield node.arg
    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        yield node.name
    elif isinstance(node, (ast.Import, ast.ImportFrom)):
        yield from (local for local, _, _ in imports(node))


def expand_aliases(bindings, assignments):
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


def default_aliases(args, parent):
    positional = [*args.posonlyargs, *args.args]
    for arg, value in zip(reversed(positional), reversed(args.defaults), strict=False):
        yield arg.arg, names(value, parent)
    for arg, value in zip(args.kwonlyargs, args.kw_defaults, strict=True):
        if value is not None:
            yield arg.arg, names(value, parent)


def bindings_for(tree, parent, parameters=None, *, definition=None):
    """Union alternatives in this scope only; never mutate enclosing aliases."""
    nodes = list(local_nodes(tree))
    shadowed = {name for node in nodes for name in local_names(node)}
    for declaration in nodes:
        if isinstance(declaration, (ast.Global, ast.Nonlocal)):
            shadowed.difference_update(declaration.names)
    bindings = defaultdict(set, {name: values.copy() for name, values in parent.items() if name not in shadowed})
    if '__package__' in shadowed:
        bindings['__package__'] = set()
    if isinstance(tree, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        for key, aliases in default_aliases(tree.args, parent if definition is None else definition):
            bindings[key].update(aliases)
    for key, values in (parameters or {}).items():
        bindings[key].update(values)
    for node in nodes:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for local, target, _ in imports(node):
                bindings[local].add(target)
    expand_aliases(bindings, [pair for node in nodes for pair in assignment_pairs(node)])
    return bindings


def keychain_factories(tree, bindings):
    # Export possible backend return types, never the factory's local imports.
    for func in local_nodes(tree):
        if not isinstance(func, ast.FunctionDef):
            continue
        returns = [n.value for n in local_nodes(func) if isinstance(n, ast.Return) and n.value is not None]
        if not returns:
            continue
        local = bindings_for(func, bindings)
        for expr in returns:
            for api in names(expr, local):
                if transport(api) == 'keychain' and live_handle(api):
                    bindings[func.name].add('<factory>' + api)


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
    def __init__(self, path: str, bindings: dict[str, set[str]], helpers, parameters=None):
        self.path = path
        self.bindings = bindings
        self.enclosing = bindings
        self.helpers = helpers
        self.parameters = parameters or {}
        self.passed = defaultdict(lambda: defaultdict(set))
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
        previous, enclosing = self.bindings, self.enclosing
        self.scope.append(getattr(node, 'name', '<lambda>'))
        # Defaults, annotations, bases and decorators execute outside the new scope.
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, ast.stmt) and child is not node.body:
                self.visit(child)
        self.bindings = bindings_for(node, enclosing, self.parameters.get(node), definition=previous)
        if not isinstance(node, ast.ClassDef):
            self.enclosing = self.bindings
        for stmt in node.body if isinstance(node.body, list) else [node.body]:
            self.visit(stmt)
        self.bindings, self.enclosing = previous, enclosing
        self.scope.pop()

    visit_FunctionDef = scoped
    visit_AsyncFunctionDef = scoped
    visit_Lambda = scoped

    def comprehension(self, node):
        # Iteration targets belong to the comprehension, not its enclosing function.
        previous = self.bindings
        self.bindings = previous.copy()
        for generator in node.generators:
            self.visit(generator.iter)
            for target in ast.walk(generator.target):
                if isinstance(target, ast.Name):
                    self.bindings[target.id] = set()
            for condition in generator.ifs:
                self.visit(condition)
        if isinstance(node, ast.DictComp):
            self.visit(node.key)
            self.visit(node.value)
        else:
            self.visit(node.elt)
        self.bindings = previous

    visit_ListComp = comprehension
    visit_SetComp = comprehension
    visit_DictComp = comprehension
    visit_GeneratorExp = comprehension

    def visit_ClassDef(self, node):
        for base in node.bases:
            for api in sorted(names(base, self.bindings)):
                self.add(base, api, 'subclass')
        self.scoped(node)

    def inspect_loader(self, node, api):
        module = loader_module(node, api, self.bindings)
        args = [*node.args, *(kw.value for kw in node.keywords)]
        if any(nonproduction(value) for arg in args if (value := literal(arg)) is not None):
            self.add(node, api, 'fixture-reference', 'nonproduction', hard=True)
        elif module is None:
            self.add(node, api, 'dynamic-code', 'dynamic', hard=True)
        else:
            self.add(node, module, 'dynamic-import')

    def pass_handles(self, node, func):
        # Bind passed handles and loaders to the actual callee's parameters only.
        formals = [*func.args.posonlyargs, *func.args.args]
        pairs = [(arg.arg, value) for arg, value in zip(formals, node.args, strict=False)]
        pairs.extend((kw.arg, kw.value) for kw in node.keywords if kw.arg)
        for param, value in pairs:
            for api in names(value, self.bindings):
                if live_handle(api) or api == 'asyncio.BaseEventLoop' or api in LOADERS:
                    self.passed[func][param].add(api)

    def visit_Call(self, node):
        if isinstance(node.func, ast.Attribute) and node.func.attr in INBOUND_METHODS:
            self.add(node, node.func.attr, 'registration', INBOUND_METHODS[node.func.attr])
        for api in sorted(names(node.func, self.bindings)):
            if api in self.helpers:
                self.pass_handles(node, self.helpers[api])
            elif api in LOADERS:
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
    package = '.'.join(PurePosixPath(path).parent.parts[1:])
    bindings = bindings_for(tree, {'<package>': {package}})
    if any(isinstance(n, (ast.Import, ast.ImportFrom)) and any(api.startswith('keyring') for _, _, api in imports(n))
           for n in ast.walk(tree)):
        keychain_factories(tree, bindings)
        expand_aliases(bindings, [pair for node in local_nodes(tree) for pair in assignment_pairs(node)])
    helpers = {f'<local>{n.name}': n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    for marker, func in helpers.items():
        bindings[func.name].add(marker)
    visitor = Visitor(path, bindings, helpers)
    visitor.visit(tree)
    # A simple path can visit each parameter once. A recursive transformation
    # that keeps extending a handle path must fail closed, not loop forever.
    for _ in range(1 + sum(len(fn.args.args + fn.args.posonlyargs + fn.args.kwonlyargs) for fn in helpers.values())):
        parameters = visitor.parameters
        changed = False
        for func, arguments in visitor.passed.items():
            for arg, values in arguments.items():
                known = parameters.setdefault(func, {}).setdefault(arg, set())
                if values - known:
                    known.update(values)
                    changed = True
        if not changed:
            break
        visitor = Visitor(path, bindings, helpers, parameters)
        visitor.visit(tree)
    else:
        raise ValueError(f'{path}: cross_process_io recursive handle propagation did not converge')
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
