"""POLA-247: shipped workflows and their first two gates, independent of registries."""

from importlib.resources import files

FLOWS = {
    'evolis-development': ('intake', 'prepare'),
    'generic-pr-development': ('intake', 'prepare'),
    'math-paper': ('intake', 'plan'),
    'evolis-release-promote': ('prepare-promote', 'verify-promote'),
}


def copy_bundle(root):
    for kind in ('workflow', 'task'):
        directory = root / kind
        directory.mkdir(exist_ok=True)
        for item in files('evolis.assets').joinpath(kind + 's').iterdir():
            if item.name.endswith('.yaml'):
                (directory / item.name).write_bytes(item.read_bytes())
