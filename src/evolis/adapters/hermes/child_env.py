"""Environment copies for subprocesses that do not own the secret vault."""

from evolis.core.config import environment

MASTER_KEY_ENV = environment.MASTER_KEY_ENV
generic_child_env = environment.generic_child_env

__all__ = ['MASTER_KEY_ENV', 'generic_child_env']
