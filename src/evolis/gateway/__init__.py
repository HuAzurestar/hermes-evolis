"""Profile-local gateway for durable external waits."""

from importlib.util import find_spec
from typing import TYPE_CHECKING

# The plugin can also be named evolis, but ships only approval ingress, not the CI dispatcher.
if TYPE_CHECKING or find_spec(f'{__name__}.client') is not None:
    from evolis.gateway.client import GatewayClient, Submission
    from evolis.gateway.github import GitHubRead
    from evolis.gateway.hermes import HermesWake
    from evolis.gateway.ledger import Owner, Projection

    __all__ = ['GatewayClient', 'GitHubRead', 'HermesWake', 'Owner', 'Projection', 'Submission']
else:
    __all__ = []
