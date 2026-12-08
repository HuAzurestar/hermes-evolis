"""Allowlisted Dashboard integration summary."""

from .dashboard_mutations import Count, NonEmpty, WireModel

__all__ = ['IntegrationStatus', 'integration_operations']


class IntegrationStatus(WireModel):
    enabled: bool
    default_connection: NonEmpty | None
    connection_count: Count


def integration_operations(operation):
    operation('/integrations', 'getIntegrations', 'Read saved Multica integration status without contacting Multica.',
              IntegrationStatus)
