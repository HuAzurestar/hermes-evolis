"""Stamp synthetic pack rows with the test Profile's actual promotion definition."""

from evolis.core.assets.asset_install import AssetManager
from evolis.train import single
from evolis.train.graph import PROMOTE

__all__ = ['install', 'prepared']


def install(root):
    if not (root / 'workflow' / (PROMOTE + '.yaml')).exists():
        AssetManager(root).mutate('install', PROMOTE)


def prepared(root, row):
    return dict(row, single=single.seal(row, single.policy(root)))
