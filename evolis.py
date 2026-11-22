"""Run Evolis directly from a checkout: python evolis.py <command>."""

from pathlib import Path
import sys

_SRC = Path(__file__).resolve().parent / 'src'

if __name__ == '__main__':
    if sys.version_info < (3, 10):
        sys.exit(f'Evolis requires Python 3.10+ (found {sys.version.split()[0]}). '
                 'Install Python 3.10+ or use your Hermes Python, then run '
                 'that interpreter with evolis.py --help.')
    sys.path.insert(0, str(_SRC))
    from evolis.cli import main

    sys.exit(main(source_dir=_SRC))
else:
    # From the checkout root, this file can shadow the installed evolis package.
    # Let ordinary imports (including unittest) resolve the checkout's submodules.
    __path__ = [str(_SRC / 'evolis')]
