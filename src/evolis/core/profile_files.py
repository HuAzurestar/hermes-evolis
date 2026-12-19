"""Shared file operations for profile assets and the installed plugin payload."""

import stat
from pathlib import Path
from tempfile import NamedTemporaryFile

__all__ = ['LifecycleError', 'atomic_write', 'child']


class LifecycleError(Exception):
    """Invalid or unsafe installation state."""


def child(parent: Path, name: str) -> Path:
    path = parent / name
    if path.is_symlink() or path.resolve() != path:
        raise LifecycleError(f"refusing redirected path: {path}")
    return path


def atomic_write(path: Path, data: bytes) -> None:
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else None
    with NamedTemporaryFile(dir=path.parent, prefix=".evolis-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.close()
            if mode is not None:
                temporary.chmod(mode)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
