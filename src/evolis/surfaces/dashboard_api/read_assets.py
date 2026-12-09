"""Read the same Profile asset inventory as the legacy dashboard."""

import json

from evolis.adapters.hermes.lifecycle import LifecycleError
from evolis.contracts.dashboard_assets import (
    AssetInventory,
    AssetPlan,
    AssetPlanReceipt,
    AssetPlanRequest,
    DefinitionDetail,
    DefinitionNode,
    WorkflowConfiguration,
)
from evolis.core.assets.asset_install import ASSET_ID, AssetManager
from evolis.core.workflow import (
    WorkflowLoadError,
    WorkflowNotFoundError,
    read_task_definition,
    read_workflow_definition,
)
from evolis.surfaces.dashboard.dashboard_assets import (
    WorkflowConfigurationChanged,
    configuration_snapshot,
    save_configuration,
    status,
)

from .access import APIError

__all__ = ['apply_upgrade', 'get_definition', 'list_assets', 'preview_upgrade', 'get_workflow_configuration',
           'save_workflow_configuration']


def get_workflow_configuration(views, dashboard, params):
    _, name = _upgrade_target(views, dashboard, params)
    try:
        revision, override = configuration_snapshot(views.queries.root, name)
        encoded = json.dumps(override, ensure_ascii=False, indent=2)
        return WorkflowConfiguration(revision=revision, override_json=encoded)
    except (LifecycleError, OSError, ValueError, RuntimeError) as exc:
        raise APIError(503) from exc


def save_workflow_configuration(views, dashboard, params, body):
    _, name = _upgrade_target(views, dashboard, params)
    try:
        revision, _ = configuration_snapshot(views.queries.root, name)
        if revision != body.revision:
            raise APIError(409)
        save_configuration(views.queries.root, name, body.revision, body.override_json)
    except (LifecycleError, WorkflowConfigurationChanged, OSError, RuntimeError) as exc:
        raise APIError(409) from exc
    return get_workflow_configuration(views, dashboard, params)


def _upgrade_target(views, dashboard, params):
    if not views.integrations_enabled:
        raise APIError(403)
    manager = AssetManager(views.queries.root, package_version=dashboard.running_version)
    name = params['name']
    if not ASSET_ID.fullmatch(name):
        raise APIError(400)
    if name not in manager.catalog['workflow']:
        raise APIError(404)
    return manager, name


def preview_upgrade(views, dashboard, params) -> AssetPlan:
    try:
        manager, name = _upgrade_target(views, dashboard, params)
        changes, revision = manager.preview_upgrade(name)
    except LifecycleError as exc:
        raise APIError(503) from exc
    return AssetPlan.model_validate({'changes': changes, 'revision': revision})


def apply_upgrade(views, dashboard, params, data: AssetPlanRequest) -> AssetPlanReceipt:
    try:
        manager, name = _upgrade_target(views, dashboard, params)
        manager.apply_upgrade((data.revision, None), name)
    except LifecycleError as exc:
        raise APIError(409) from exc
    return AssetPlanReceipt(workflow=name, revision=data.revision)


def get_definition(views, _dashboard, params) -> DefinitionDetail:
    if not views.integrations_enabled:
        raise APIError(403)
    root, name = views.queries.root, params['name']
    try:
        if params['kind'] == 'task':
            task = read_task_definition(root, name)
            return DefinitionDetail(title=task.title, nodes=[])
        workflow = read_workflow_definition(root, name)
    except WorkflowNotFoundError as exc:
        raise APIError(404) from exc
    except WorkflowLoadError as exc:
        raise APIError(503) from exc
    return DefinitionDetail(title=None, nodes=[DefinitionNode(id=node.id, task=node.uses, depends_on=node.rely)
                                                for node in workflow.tasks])


def list_assets(views, dashboard, _params) -> AssetInventory:
    if not views.integrations_enabled:
        raise APIError(403)
    try:
        rows = status(views.queries.root, dashboard.running_version)
    except (LifecycleError, OSError, ValueError, RuntimeError) as exc:
        raise APIError(503) from exc
    return AssetInventory.model_validate({'items': rows})
