"""Allowlisted Dashboard integration summary."""

from typing import Annotated

from pydantic import StringConstraints

from .dashboard_mutations import Count, NonEmpty, WireModel

__all__ = ['IntegrationStatus', 'IntegrationConfiguration', 'integration_operations']


class IntegrationStatus(WireModel):
    enabled: bool
    default_connection: NonEmpty | None
    connection_count: Count


class IntegrationConfiguration(WireModel):
    revision: Annotated[str, StringConstraints(pattern=r'^[0-9a-f]{64}$')]
    settings_json: Annotated[str, StringConstraints(max_length=16000)]


def integration_operations(operation):
    operation('/integrations', 'getIntegrations', 'Read saved Multica integration status without contacting Multica.',
              IntegrationStatus)
    path = '/integrations/configuration'
    operation(path, 'getIntegrationConfiguration', 'Read local non-secret Multica settings. Operator proxy required.',
              IntegrationConfiguration)
    operation(path, 'saveIntegrationConfiguration',
              'Save revision-bound local Multica settings. Operator and CSRF required.',
              IntegrationConfiguration, body=IntegrationConfiguration)
