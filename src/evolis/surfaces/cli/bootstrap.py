"""Source-checkout dependency bootstrap; installed entry points never call it."""

import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from ...adapters.hermes.child_env import generic_child_env


def venv_python(directory: Path) -> Path:
    return directory / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')


def usable(directory: Path) -> bool:
    python = venv_python(directory)
    if not (directory / 'pyvenv.cfg').is_file() or not python.is_file():
        return False
    try:
        return subprocess.run([str(python), '-I', '-c', 'import dotenv, ruamel.yaml, cryptography, keyring'],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              env=generic_child_env()).returncode == 0
    except OSError:
        return False


def source_python(checkout: Path) -> Path:
    managed = checkout / '.evolis-venv'
    for directory in (managed, checkout / '.venv'):
        if not directory.is_symlink() and usable(directory):
            return venv_python(directory)
    if managed.exists() or managed.is_symlink():
        raise RuntimeError(f'{managed} is not usable; move it aside and retry (it is not overwritten)')

    print('evolis: preparing local Python dependencies in .evolis-venv (first run only)…', file=sys.stderr)
    # Publish only a complete environment. Only its Python is invoked after
    # relocation; venv activation scripts and generated pip launchers are not used.
    with TemporaryDirectory(dir=checkout, prefix='.evolis-venv-build-') as temporary:
        staged = Path(temporary) / 'venv'
        env = generic_child_env()
        subprocess.run([sys.executable, '-I', '-m', 'venv', str(staged)], check=True, env=env)
        subprocess.run([str(venv_python(staged)), '-I', '-m', 'pip', '--isolated', '--disable-pip-version-check',
                        '--no-input', 'install', str(checkout)], check=True, env=env)
        if not usable(staged):
            raise RuntimeError('installed dependencies could not be imported')
        try:
            staged.rename(managed)
        except OSError:
            # Another invocation may have published first. Never overwrite it.
            if managed.is_symlink() or not usable(managed):
                raise
    return venv_python(managed)


def retry_source(source_dir: Path, argv: list[str]) -> int:
    python = source_python(source_dir.parent)
    # Import this checkout even when the venv has an installed copy. Do not
    # pass source_dir to the child: a dependency failure cannot retry forever.
    code = ('import sys; sys.path.insert(0, sys.argv.pop(1)); '
            'from evolis.cli import main; sys.exit(main())')
    # This re-executes the original Evolis command, not a generic helper.
    return subprocess.run([str(python), '-I', '-c', code, str(source_dir), *argv]).returncode
