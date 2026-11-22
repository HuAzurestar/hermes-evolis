"""Locate the Hermes runtime belonging to the CLI on PATH."""

from hashlib import sha256
import json
from pathlib import Path
import subprocess

from .bootstrap import venv_python
from .lifecycle import LifecycleError, resolve_root


def cli_root(launcher: Path) -> Path:
    result = subprocess.run([str(launcher), '--profile', 'default', 'config', 'path'],
                            capture_output=True, encoding='utf-8', errors='replace', timeout=30)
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


def discover_runtime(launcher: Path) -> tuple[Path, Path]:
    root = cli_root(launcher)
    bound = launcher.resolve()
    candidates = []
    # A packaged console script normally lives next to its interpreter. A
    # managed source launcher lives under <checkout>/.hermes/bin instead.
    if bound.parent.name == 'bin' and bound.parent.parent.name == '.hermes':
        project = bound.parent.parent.parent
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
