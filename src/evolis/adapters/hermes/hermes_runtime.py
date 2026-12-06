"""Locate the Hermes runtime belonging to the CLI on PATH."""

import ast
from hashlib import sha256
import json
from pathlib import Path
import subprocess

from ...surfaces.cli.bootstrap import venv_python
from evolis.core.config.environment import generic_child_env
from .lifecycle import LifecycleError, resolve_root

# The relocatable uv console entry point has no profile routing of its own.
# Unknown launchers (including wrappers and Windows executables) still use
# capability discovery, even if there happens to be a Python beside them.
_UV_CONSOLE_SCRIPT = b'''#!/bin/sh
\'\'\'exec\' "$(dirname -- "$(realpath -- "$0")")"/\'python\' "$0" "$@"
\' \'\'\'
# -*- coding: utf-8 -*-
import sys
from hermes_cli.main import main
if __name__ == "__main__":
    if sys.argv[0].endswith("-script.pyw"):
        sys.argv[0] = sys.argv[0][:-11]
    elif sys.argv[0].endswith(".exe"):
        sys.argv[0] = sys.argv[0][:-4]
    sys.exit(main())
'''


def console_python(bound: Path) -> Path | None:
    if not bound.is_file():
        return None
    try:
        with bound.open('rb') as stream:
            if stream.read(len(_UV_CONSOLE_SCRIPT) + 1) != _UV_CONSOLE_SCRIPT:
                return None
    except OSError:
        return None
    python = bound.with_name('python')
    return python if python.is_file() else None


def cli_root(launcher: Path) -> Path:
    result = subprocess.run([str(launcher), '--profile', 'default', 'config', 'path'],
                            capture_output=True, encoding='utf-8', errors='replace', timeout=30, env=generic_child_env())
    lines = result.stdout.strip().splitlines()
    config = Path(lines[-1]) if lines else Path()
    if result.returncode or not config.is_absolute() or config.name != 'config.yaml' or config.parent.parent == config.parent:
        raise LifecycleError('could not read the Hermes data root from `hermes --profile default config path`')
    return config.parent.resolve()


def recorded_python(project: Path, data_root: Path) -> Path | None:
    key = sha256(str(project).encode('utf-8')).hexdigest()[:16]
    state = data_root / 'installs' / key
    try:
        facts = json.loads((state / 'facts.json').read_text(encoding='utf-8-sig'))
        environment = Path(facts['packages']['venv']['environment'])
        if (environment.is_absolute() and environment.resolve().is_relative_to((state / 'environments').resolve())
                and (environment / 'pyvenv.cfg').is_file()):
            return venv_python(environment)
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return None


def reported_project(launcher: Path) -> Path | None:
    # Published forwarding scripts are not always symlinks. Ask the same
    # launcher for its runtime command and read the checkout literal from the
    # managed launcher format. Never execute or evaluate the reported code:
    # the interpreter it names is only the bootstrap interpreter.
    try:
        result = subprocess.run([str(launcher), '--print-runtime-command'],
                                capture_output=True, encoding='utf-8', errors='replace', timeout=10,
                                env=generic_child_env())
        if result.returncode:
            return None
        argv = json.loads(result.stdout)
        if (not isinstance(argv, list) or len(argv) != 4 or argv[1:3] != ['-I', '-c']
                or not isinstance(argv[3], str)):
            return None
        projects = set()
        for statement in ast.parse(argv[3]).body:
            if not isinstance(statement, ast.Expr) or not isinstance(statement.value, ast.Call):
                continue
            call = statement.value
            if (ast.unparse(call.func) == 'sys.path.insert' and not call.keywords and len(call.args) == 2
                    and isinstance(call.args[0], ast.Constant) and type(call.args[0].value) is int
                    and call.args[0].value == 0 and isinstance(call.args[1], ast.Constant)
                    and isinstance(call.args[1].value, str)):
                path = Path(call.args[1].value)
                if path.is_absolute():
                    projects.add(path.resolve())
        if len(projects) == 1:
            return projects.pop()
    except (OSError, subprocess.SubprocessError, SyntaxError, ValueError):
        pass
    return None


def discover_runtime(launcher: Path) -> tuple[Path, Path]:
    root = cli_root(launcher)
    bound = launcher.resolve()
    candidates = []
    # A packaged console script normally lives next to its interpreter. A
    # managed source launcher lives under <checkout>/.hermes/bin instead.
    managed = bound.parent.name == 'bin' and bound.parent.parent.name == '.hermes'
    if not managed:
        python = console_python(bound)
        if python is not None:
            try:
                if resolve_root(python) == root:
                    return root, python
            except (LifecycleError, OSError):
                pass
    project = bound.parent.parent.parent if managed else reported_project(launcher)
    if project is not None:
        for owner in dict.fromkeys((root, project.parent)):
            python = recorded_python(project, owner)
            if python is not None:
                candidates.append(python)
        candidates.extend(venv_python(project / name) for name in ('venv', '.venv'))
    else:
        candidates.extend(bound.with_name(name) for name in ('python', 'python3', 'python.exe'))
    for python in dict.fromkeys(candidates):
        if not python.is_file():
            continue
        try:
            if resolve_root(python) == root:
                return root, python
        except (LifecycleError, OSError):
            continue
    raise LifecycleError('the Hermes command was found, but no compatible runtime for its data root could be verified. '
                         'Check `hermes doctor` or use HERMES_PYTHON for a custom installation.')
