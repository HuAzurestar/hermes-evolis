"""Dashboard asset inventory contracts."""

from typing import Annotated, Literal

from pydantic import StringConstraints

from .dashboard_mutations import NonEmpty, WireModel

__all__ = ['AssetInventory', 'AssetPlan', 'AssetPlanRequest', 'AssetPlanReceipt',
           'DefinitionDetail', 'DefinitionKind', 'DefinitionNode', 'WorkflowConfiguration', 'asset_operations']

DefinitionKind = Literal['workflow', 'task']


class AssetRow(WireModel):
    kind: Literal['plugin', 'workflow', 'task']
    name: NonEmpty
    installed: str | None
    bundled: str | None
    state: Literal['available', 'installed', 'missing', 'conflict', 'modified', 'customized',
                   'update available', 'newer', 'unmanaged']


class AssetInventory(WireModel):
    items: list[AssetRow]


class DefinitionNode(WireModel):
    id: NonEmpty
    task: NonEmpty
    depends_on: tuple[str, ...]


class DefinitionDetail(WireModel):
    title: str | None
    nodes: list[DefinitionNode]


PlanRevision = Annotated[str, StringConstraints(pattern=r'^[a-f0-9]{64}$')]


class AssetChange(WireModel):
    kind: DefinitionKind
    name: NonEmpty
    installed: str | None
    bundled: str
    content_changed: bool


class AssetPlan(WireModel):
    changes: list[AssetChange]
    revision: PlanRevision


class AssetPlanRequest(WireModel):
    revision: PlanRevision
    confirm: Literal['apply']


class AssetPlanReceipt(WireModel):
    workflow: NonEmpty
    revision: PlanRevision


class WorkflowConfiguration(WireModel):
    revision: PlanRevision
    override_json: Annotated[str, StringConstraints(max_length=16000)]


def asset_operations(operation, parameter):
    operation('/assets', 'listAssets', 'Read local asset inventory without installing or repairing anything.',
              AssetInventory)
    operation('/assets/{kind}/{name}', 'getAssetDefinition', 'Read locally authored asset structure.', DefinitionDetail,
              [parameter('kind', DefinitionKind, location='path', description='Asset kind.'),
               parameter('name', NonEmpty, location='path', description='Asset name.')])
    path = '/assets/workflow/{name}/upgrade'
    name = parameter('name', NonEmpty, location='path', description='Bundled Workflow name.')
    operation(path, 'previewAssetUpgrade', 'Preview local Workflow install or upgrade. Operator proxy required.',
              AssetPlan, [name])
    config = '/assets/workflow/{name}/configuration'
    operation(config, 'getWorkflowConfiguration', 'Read a revision-bound local override. Operator proxy required.',
              WorkflowConfiguration, [name])
    operation(config, 'saveWorkflowConfiguration',
              'Save an override for future Runs. Operator proxy and CSRF required.',
              WorkflowConfiguration, [name], body=WorkflowConfiguration)
    operation(path, 'applyAssetUpgrade', 'Apply the exact preview. Operator proxy and CSRF required.',
              AssetPlanReceipt, [name], body=AssetPlanRequest)
