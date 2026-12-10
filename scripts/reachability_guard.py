"""Ratchet production assembly reachability and ownership of low-level writes."""
from __future__ import annotations

import ast

if __package__:
    from .architecture_guard import ROOT, imports, read_modules
else:
    from architecture_guard import ROOT, imports, read_modules

# Explicit roots, not every file that happens to live under surfaces/.
ROOTS = frozenset({
    'evolis.surfaces.cli.cli', 'evolis.surfaces.daemon.server',
    'evolis.surfaces.dashboard.dashboard', 'evolis.surfaces.dashboard_api.app',
})
# Structural implementations need registration because a Protocol does not
# require inheritance. Nominal subclasses are discovered independently below.
IMPLEMENTATIONS = {
    'HostAdapter': {'evolis.adapters.claude_code.adapter.ClaudeCodeAdapter'},
    'VcsPort': {'evolis.connectors.github.merge_train.GitHubTrainVcs'},
    'WorkflowProvider': set(),
    'TrajectoryStore': {'evolis.core.trajectory.v1_store.SQLiteTrajectoryStore'},
    'CostCatalog': {'evolis.core.cost.catalog.PackagedCostCatalog'},
    'TrackerPort': {'evolis.connectors.multica.multica_tracker.MulticaTracker'},
    'DelegationPort': {'evolis.connectors.multica.multica_delegation.MulticaDelegation'},
}
OWNERS = {
    'wake': frozenset({
        'evolis.adapters.hermes.external_await', 'evolis.adapters.hermes.clarify_wake',
        'evolis.adapters.hermes.external_wake_cli', 'evolis.adapters.hermes.wake_state',
    }),
    'snapshot': frozenset({'evolis.core.run_store', 'evolis.storage.state', 'evolis.storage.train_dispatch'}),
}
WAKE_SYMBOLS = frozenset({'_deliver_wake', 'resume_local_session', 'resume_profile_session', 'inject_message'})
SNAPSHOT_SYMBOLS = frozenset({'save_run', '_publish'})


def reachable(modules, roots=ROOTS):
    missing = roots - modules.keys()
    if missing:
        raise ValueError(f'Production roots missing: {sorted(missing)}')
    seen, pending = set(), list(roots)
    while pending:
        name = pending.pop()
        if name in seen or name not in modules:
            continue
        seen.add(name)
        pending.extend(edge.target for edge in imports(modules[name], modules))
    return seen


def tail(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ''


def unreachable(modules, roots=ROOTS):
    seen = reachable(modules, roots)
    registered = {port: set(classes) for port, classes in IMPLEMENTATIONS.items()}
    aliases = {'Tier2HostAdapter': 'HostAdapter', 'Tier3HostAdapter': 'HostAdapter',
               **{port: port for port in registered}}
    actual = set()
    for name, module in modules.items():
        if name.startswith('evolis.ports.'):
            continue
        imported = {imp.asname or imp.name: imp.name for node in ast.walk(module.tree)
                    if isinstance(node, ast.ImportFrom) for imp in node.names}
        for node in module.tree.body:
            if isinstance(node, ast.ClassDef):
                candidate = f'{name}.{node.name}'
                actual.add(candidate)
                for base in node.bases:
                    symbol = tail(base)
                    if port := aliases.get(imported.get(symbol, symbol)):
                        registered[port].add(candidate)
    findings = set()
    for port, classes in registered.items():
        if not classes:
            findings.add(f'{port}: no registered implementation')
        for cls in classes:
            if cls not in actual:
                findings.add(f'{port}: missing {cls}')
            elif cls.rpartition('.')[0] not in seen:
                findings.add(f'{port}: {cls}')
    return findings


def ownership_violations(modules):
    findings = set()
    for name, module in modules.items():
        aliases = {member.asname: member.name for node in ast.walk(module.tree)
                   if isinstance(node, ast.ImportFrom) for member in node.names if member.asname}
        for node in ast.walk(module.tree):
            if not isinstance(node, ast.Call):
                continue
            symbol = tail(node.func)
            original = aliases.get(symbol, symbol)
            kind = 'wake' if original in WAKE_SYMBOLS else 'snapshot' if original in SNAPSHOT_SYMBOLS else None
            if kind and name not in OWNERS[kind]:
                findings.add(f'{kind}: {name}:{original}')
    return findings


def scan(root=ROOT):
    modules = read_modules(root)
    return unreachable(modules), ownership_violations(modules)


if __name__ == '__main__':
    for label, findings in zip(('ports', 'ownership'), scan()):
        print(f'{label}: {len(findings)}')
        for finding in sorted(findings):
            print(f'  {finding}')
