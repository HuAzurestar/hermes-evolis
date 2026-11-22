"""Run Evolis directly from a checkout: python evolis.py <command>."""

from pathlib import Path
import sys

_SRC = Path(__file__).resolve().parent / 'src'

if __name__ == '__main__':
    sys.path.insert(0, str(_SRC))
    from evolis.cli import main

    sys.exit(main())
else:
    # From the checkout root, this file can shadow the installed evolis package.
    # Let ordinary imports (including unittest) resolve the checkout's submodules.
    __path__ = [str(_SRC / 'evolis')]
