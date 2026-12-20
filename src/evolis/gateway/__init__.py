"""Profile-local gateway for durable external waits."""

from importlib import import_module
from importlib.util import find_spec
from typing import TYPE_CHECKING

# Loading a transport from a connector must not import the CI dispatcher's
# continuation -> checkout -> connector chain during package initialization.
if TYPE_CHECKING:
    from evolis.gateway.client import GatewayClient, Submission
    from evolis.gateway.github import GitHubRead
    from evolis.gateway.hermes import HermesWake
    from evolis.gateway.ledger import Owner, Projection

__all__ = ['GatewayClient', 'GitHubRead', 'HermesWake', 'Owner', 'Projection', 'Submission']
if not TYPE_CHECKING and find_spec(f'{__name__}.client') is None:
    __all__ = []  # Relocated Hermes payload: no CI dispatcher.


def __getattr__(name: str):
    if name not in __all__:
        raise AttributeError(name)
    if name in ('GatewayClient', 'Submission'):
        module = import_module('evolis.gateway.client')
    elif name in ('Owner', 'Projection'):
        module = import_module('evolis.gateway.ledger')
    elif name == 'HermesWake':
        module = import_module('evolis.gateway.hermes')
    else:
        module = import_module('evolis.gateway.github')
    return getattr(module, name)
