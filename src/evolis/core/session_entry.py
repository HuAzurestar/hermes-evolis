"""The planning contract for creating a Session-bound Run.

A planner resolves an entry under the profile binding lock. It does not create
Runs, grant control, or modify the host's logout tickets.
"""

from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Protocol, cast

from .config import workflow_config
from .workflow_registry import WorkflowRegistry

__all__ = ['EntryPlan', 'EntryPlanner', 'EntryServices', 'LoggedOutIssue', 'bind_entry', 'plan_entry']


@dataclass(frozen=True)
class LoggedOutIssue:
    run_id: str
    revision: int
    session_key: str
    logout_turn: str

    def receipt(self, issue: dict[str, object]) -> str:
        return f"已承接同会话上游工单 {issue['identifier']}（来源 Run {self.run_id}）"

    def promotion_args(self, scope: dict[str, object], view: dict[str, object],
                       args: dict[str, str]) -> tuple[dict[str, object], dict[str, object]]:
        """Only the host ticket identifies the Run; never narrow the planner's uniqueness check."""
        issue = cast('dict[str, object]', scope.get('issue') or {})
        bound = cast('dict[str, object]', view.get('multica_issue') or {})
        identity = ('workspace_id', 'project_id', 'issue_id', 'identifier', 'repository',
                    'connection', 'connection_fingerprint')
        if (view['run_id'] != self.run_id or view['workflow_name'] != 'evolis-development' or view['state'] != 'S'
                or scope.get('review_only') or not issue.get('identifier') or not issue.get('issue_id')
                or not issue.get('repository') or issue['repository'] != scope['repository']
                or any(bound.get(key) != issue.get(key) for key in identity)):
            raise ValueError('Carryover requires a completed development Run with a verified issue.')
        if (args.get('workflow_name') != 'evolis-release-promote'
                or args.keys() - {'workflow_name', 'issue_url', 'summary'}
                or args.get('issue_url', issue['issue_id']) not in filter(None, (
                    issue['issue_id'], issue['identifier'], issue.get('issue_url')))):
            raise ValueError('Use the verified source issue without overrides for promotion.')
        ref = issue.get('issue_url') or issue['issue_id']
        return {**args, 'issue_url': ref, 'repository': scope['repository']}, issue


@dataclass(frozen=True)
class EntryPlan:
    workflow: Any  # RunStore retains validation of the workflow identifier.
    summary: str | None
    scope: dict[str, Any] | None = None
    workspace_selection: object = None
    repository_resolution: dict[str, Any] | None = None
    development_issue: dict[str, Any] | None = None


class EntryPlanner(Protocol):
    def __call__(self, args: dict[str, Any], summary: str | None, *,
                 expected_issue: dict[str, Any] | None) -> EntryPlan: ...


def bind_entry(plan: EntryPlan, registry: WorkflowRegistry | None) -> EntryPlan:
    """Apply the resolved workflow's entry hook before publishing the Run."""
    if registry is None or not isinstance(plan.workflow, str):
        return plan
    hook = registry.hooks(plan.workflow).entry_binding
    if hook is None:
        return plan
    workflow = plan.workflow
    bound = hook(plan)
    if not isinstance(bound, EntryPlan) or bound.workflow != workflow:
        raise ValueError('An entry binding hook must return an EntryPlan for the same workflow.')
    return bound


@dataclass(frozen=True)
class EntryServices:
    development_workflows: tuple[str, ...]
    promotion_workflow: str
    promotion_repository: str
    select_development: Callable[..., tuple[Any, str, object, dict[str, Any] | None]]
    load_projects: Callable[[Path], Any]
    freeze_scope: Callable[..., dict[str, Any]]
    freeze_project: Callable[..., Any]
    promotion_source: Callable[[dict[str, Any], str | None], Any]
    normalize_summary: Callable[..., str | None]
    load_effective: Callable[..., dict[str, Any]]
    workspace_error: type[Exception]


def plan_entry(root: Path, services: EntryServices, args: dict[str, Any], summary: str | None, *,
               expected_issue: dict[str, Any] | None) -> EntryPlan:
    """Resolve a launch plan without creating Runs or assigning authority."""
    workflow = args.get('workflow_name')
    repository = args.get('repository')
    if workflow == services.promotion_workflow:
        if repository not in (None, services.promotion_repository):
            raise ValueError('The bundled promotion policy is scoped to the Evolis repository.')
        if not args.get('issue_url'):
            raise ValueError('Release promotion requires a user-confirmed Multica source issue.')
        repository = services.promotion_repository
    if workflow in services.development_workflows or 'issue_url' in args or repository is not None:
        entry = _plan_development(root, services, {**args, 'repository': repository},
                                  EntryPlan(workflow, summary), expected_issue)
    elif 'release_branch' in args or 'review_only' in args:
        raise ValueError('A release_branch or review_only requires the Evolis development workflow.')
    else:
        entry = EntryPlan(workflow, summary)
    return _freeze_entry_config(root, services, entry)


def _plan_development(root: Path, services: EntryServices, args: dict[str, Any], entry: EntryPlan,
                      expected_issue: dict[str, Any] | None) -> EntryPlan:
    routing: dict[str, Any] = {}
    projects = services.load_projects(root) if 'issue_url' in args else None
    summary = entry.summary
    workflow, repo, selection, issue = services.select_development(
        root, workflow_name=entry.workflow, issue_url=args.get('issue_url'), repository=args['repository'],
        expected_issue=expected_issue, include_title=summary is None, projects=projects, routing=routing)
    if issue:
        title = services.normalize_summary(issue.pop('title', None), truncate=True)
        if summary is None and title:
            summary = services.normalize_summary(f"{issue['identifier']}: {title}", truncate=True)
    scope = services.freeze_scope(root, workflow, repo, issue, args)
    resolution = None
    if routing:
        resolution = {key: routing[key] for key in ('repository', 'source')}
        scope['repository_resolution'] = resolution
    if (project := routing.get('project')) is not None:
        scope['project_context'] = services.freeze_project(projects, project, workflow, repo)
    if workflow == services.promotion_workflow:
        if not issue:
            raise services.workspace_error('Release promotion requires a verified Multica source issue.')
        scope['promotion_source_run'] = services.promotion_source(scope['issue'], args.get('source_run_id'))
        issue = None
    return EntryPlan(workflow, summary, scope, selection, resolution, issue)


def _freeze_entry_config(root: Path, services: EntryServices, entry: EntryPlan) -> EntryPlan:
    """Freeze config after repository selection, including the legacy math route."""
    workflow = entry.workflow
    if not isinstance(workflow, str) or workflow not in workflow_config.WORKFLOWS:
        return entry
    scope = {} if entry.scope is None else entry.scope
    selection = entry.workspace_selection
    policy = services.load_effective(root, workflow, scope.get('repository'), scope.get('project_context'),
                                     issue=scope.get('issue'))
    if workflow == workflow_config.MATH_PAPER and not scope and policy.get('repository'):
        # A legacy policy or a Workflow override is not a repository choice.
        _, repo, selection, _ = services.select_development(root, workflow_name=workflow)
        if repo.casefold() != policy['repository'].casefold():
            raise services.workspace_error('Workflow repository does not match the authorized repository.')
        scope['repository'] = policy['repository'] = repo
        policy['resources']['repositories'] = repo
    scope['workflow_config'] = policy
    if bound := scope.get('issue'):
        _freeze_roles(bound, policy['roles'])
    return replace(entry, scope=scope, workspace_selection=selection)


def _freeze_roles(bound: dict[str, Any], assignments: dict[str, Any]) -> None:
    roles = dict(bound.get('roles', {}))
    for name, assignment in assignments.items():
        if any(roles.get(name, {}).get(key) != value for key, value in assignment.items()):
            roles[name] = assignment
    bound['roles'] = roles
