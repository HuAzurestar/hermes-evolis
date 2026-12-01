"""Environment copies for subprocesses that do not own the secret vault."""

import os
from collections.abc import Mapping

MASTER_KEY_ENV = 'EVOLIS_SECRET_MASTER_KEY'


def generic_child_env(source: Mapping[str, str] | None = None) -> dict[str, str]:
    if source is None:
        source = os.environ
    return {key: value for key, value in source.items() if key.upper() != MASTER_KEY_ENV}