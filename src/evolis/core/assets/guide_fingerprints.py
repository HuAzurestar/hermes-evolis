"""Read immutable Task Guide bytes from the installed Evolis distribution."""

from dataclasses import dataclass
from hashlib import sha256
from importlib.metadata import version
from importlib.resources import files
from re import fullmatch

__all__ = ['PackagedTaskGuide', 'load_packaged_task_guide']


@dataclass(frozen=True)
class PackagedTaskGuide:
    """The packaged YAML as shipped, not a working Profile's editable copy."""

    task_id: str
    package_version: str
    data: bytes

    @property
    def reference(self) -> str:
        return f'package:hermes-evolis@{self.package_version}:tasks/{self.task_id}.yaml'

    @property
    def fingerprint(self) -> str:
        return f'{self.package_version}+sha256:{sha256(self.data).hexdigest()}'


def load_packaged_task_guide(task_id: str) -> PackagedTaskGuide:
    """Resolve one bundled Task by ID, without consulting the Profile or Git."""
    if not fullmatch(r'[a-z][a-z0-9-]*', task_id):
        raise ValueError('Invalid bundled Task ID.')
    resource = files('evolis.assets').joinpath('tasks').joinpath(f'{task_id}.yaml')
    return PackagedTaskGuide(task_id, version('hermes-evolis'), resource.read_bytes())
