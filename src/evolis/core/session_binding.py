"""Profile-local Run control. Only the host adapter constructs a Caller."""

import json
import re
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

from ..connectors.multica.multica_intake import binding as multica_binding
from .config.snapshot import ConfigStore
from .config.workflow_config import load_effective
from .run_events import continuation_revoked, read_observations
from .run_store import RunConflictError, RunStore, normalize_summary
from .session_entry import EntryPlan, EntryPlanner, EntryServices, bind_entry, plan_entry
from .workflow import CapabilityRegistry, list_workflow_ids
from .workflow_registry import WorkflowRegistry

__all__ = ['Caller', 'ControlDenied', 'KEEP_BLOCKED', 'LEGACY_RESUME_BLOCKED', 'RESUME_BLOCKED',
           'SessionBinding', 'active_block', 'blocked_form', 'is_local_route', 'local_route_profile',
           'ordinary_block', 'require_controller', 'require_current_turn', 'require_execution', 'run_view',
           'terminal_state']


_LOCAL_DM_ROUTE = re.compile(r'agent:([^:\s]+):local:dm:[^:\s]+')


def local_route_profile(session_key: str) -> str | None:
    """Return the Profile of a well-formed local direct session route."""
    match = _LOCAL_DM_ROUTE.fullmatch(session_key)
    return match[1] if match else None


def is_local_route(session_key: str) -> bool:
    return local_route_profile(session_key) is not None


class ControlDenied(ValueError):
    """This call has no authority to perform the requested operation."""


@dataclass(frozen=True)
class Caller:
    session_id: str
    session_key: str


def terminal_state(snapshot):
    if (snapshot.get('control') or {}).get('cancelled') or snapshot.get('status') == 'cancelled':
        return 'cancelled'
    states = snapshot['task_states'].values()
    if 'F' in states:
        return 'failed'
    if all(state == 'S' for state in states):
        return 'completed'
    return None


@dataclass(frozen=True)
class _LoggedOutIssue:
    run_id: str
    revision: int
    session_key: str
    logout_turn: str


def require_controller(snapshot, caller):
    """Authorize by host identity, never by the saved delivery route."""
    if not isinstance(caller, Caller) or not caller.session_id:
        raise ControlDenied('A confirmed main Hermes session is required.')
    control = snapshot.get('control') or {}
    binding = control.get('binding') or {}
    if binding.get('session_id') != caller.session_id or not binding.get('binding_id'):
        raise ControlDenied('This session does not control the Run.')
    return control


def require_current_turn(store, snapshot, turn_id):
    if turn_id is None or not (snapshot.get('control') or {}).get('stop_revision'):
        return
    binding_id = snapshot['control']['binding']['binding_id']
    if any(event['kind'] == 'delivery_consumed' and event['turn_id'] == turn_id
           and event['binding_id'] == binding_id and continuation_revoked(snapshot, event)
           for event in read_observations(store, snapshot)):
        raise ControlDenied('This continuation Turn was revoked by a Run stop.')


def require_execution(snapshot, caller, *, task_id, claim_id=None):
    """Check execution against the snapshot to be committed; omit claim_id only for an initial claim."""
    control = require_controller(snapshot, caller)
    if control.get('execution_allowed') is not True:
        raise ControlDenied('Run execution is not permitted.')
    if control.get('session_ended'):
        raise ControlDenied('Reconnect the designated Session before using the Run.')
    state = snapshot['task_states'].get(task_id)
    claim = control.get('claims', {}).get(task_id) or {}
    if claim_id is None:
        if state == 'P' and not claim:
            return
    elif (state == 'R' and claim_id and claim.get('claim_id') == claim_id
          and claim.get('binding_id') == control['binding']['binding_id']):
        return
    raise ControlDenied('The task is not claimable or the current claim is invalid.')


KEEP_BLOCKED = 'Keep blocked'
RESUME_BLOCKED = 'Authorize review request'
LEGACY_RESUME_BLOCKED = 'Confirm and resume this Task'


def active_block(snapshot, task_name, claim_id, binding_id):
    """Find the current lock, not an earlier attempt on this claim."""
    decisions = snapshot['decisions']
    for decision in reversed(decisions):
        if (decision.get('task_name') == task_name and decision.get('claim_id') == claim_id
                and decision.get('binding_id') == binding_id and decision.get('to') == 'B'
                and decision['kind'] in ('interaction_wait', 'clarify_wait', 'checkout')):
            return decision
    claim = (snapshot['control'].get('claims') or {}).get(task_name) or {}
    revision = claim.get('inherited_block_revision')
    if (claim.get('claim_id') == claim_id and claim.get('binding_id') == binding_id
            and type(revision) is int and 1 <= revision <= len(decisions)):
        decision = decisions[revision - 1]
        if decision.get('task_name') == task_name and decision.get('to') == 'B' and ordinary_block(snapshot, decision):
            return decision
    return None


def _review_target(snapshot, task_name, issue):
    from ..workflows.development import development_delivery as dev
    from ..connectors.github import github_delivery as gh
    from ..connectors.git.workspace import WorkspaceError

    workflow = snapshot['definition']['id']
    if task_name != 'review' or issue is None or workflow not in ('multica-github-delivery', dev.WORKFLOW):
        return None
    task = next((node['task'] for node in snapshot['definition']['tasks'] if node['id'] == task_name), {})
    if gh.REQUEST not in task.get('tools', ()):
        return None
    try:
        result = dev._published(snapshot) if workflow == dev.WORKFLOW else gh._receipt(snapshot, gh.DRAFT, accepted=True)
        pr, head = result['pr_url'], result['head_sha']
    except (WorkspaceError, KeyError, TypeError):
        return None
    if (isinstance(pr, str) and re.fullmatch(r'https://github\.com/[\w.-]+/[\w.-]+/pull/[1-9][0-9]*', pr)
            and isinstance(head, str) and re.fullmatch('[a-f0-9]{40}', head)):
        return pr, head, workflow
    return None


def blocked_form(snapshot, wait):
    """Only a scoped approval, never an ordinary Checkout, requires a form."""
    from ..workflows.development.builtin_pipeline import pending_approval
    from ..workflows.math_paper.math_landing import pending_approval as paper_approval

    if approval := (pending_approval(snapshot, wait['task_name'], wait.get('claim_id'))
                    or paper_approval(snapshot, wait['task_name'], wait.get('claim_id'))):
        return approval[1]
    if target := _review_target(snapshot, wait['task_name'], multica_binding(snapshot)):
        pr, head, workflow = target
        operation = ('move this issue to In Review and request review'
                     if workflow == 'multica-github-development' else 'request review on this issue')
        return {'question': f'May Evolis {operation} for {pr} at head {head}?',
                'choices': [KEEP_BLOCKED, RESUME_BLOCKED]}
    return None


def _checkout_block(wait):
    return wait['kind'] == 'checkout' and (wait.get('action') == 'blocked' or bool(wait.get('external_question')))


def ordinary_block(snapshot, wait):
    return _checkout_block(wait) and blocked_form(snapshot, wait) is None


def _blocker_view(snapshot, task_name, claim, binding_id):
    wait = active_block(snapshot, task_name, claim['claim_id'], binding_id)
    if wait is None:
        return None
    if wait['kind'] == 'interaction_wait':
        return {'kind': 'interaction_wait', 'interaction_id': wait['interaction_id'],
                'interaction_spec': wait['interaction_spec']}
    if wait['kind'] == 'clarify_wait':
        kind, form = 'native_clarify', wait.get('retry_form')
    elif form := blocked_form(snapshot, wait):
        kind, form = 'approval', [form]
    elif _checkout_block(wait):
        return {'kind': 'human_reply', **({'question': wait['external_question']} if wait.get('external_question')
                                        else {'reason': wait['metadata']['reason']})}
    else:
        return None
    result: dict[str, object] = {'kind': kind, 'tool': 'clarify'}
    if form:
        result['arguments'] = {'questions': form}
    return result


def _guide_version(task_name: str, title: str, guide: str, tools: list[str]) -> str:
    return sha256(json.dumps([task_name, title, guide, tools], ensure_ascii=True).encode('ascii')).hexdigest()


def _view(snapshot: Any) -> dict[str, Any]:
    view: dict[str, Any] = {'run_id': snapshot['run_id'], 'workflow_name': snapshot['definition']['id']}
    if issue := multica_binding(snapshot):
        view['multica_issue'] = issue
    scope: dict[str, Any] = snapshot.get('execution_scope') or {}
    if source := scope.get('issue') or snapshot.get('control', {}).get('development_issue'):
        view['intake_target'] = {key: source[key] for key in (
            'workspace_id', 'issue_id', 'project_id', 'identifier', 'repository', 'connection') if key in source}
    if scope:
        keys = ('tracker', 'repository', 'release_branch', 'review_only')
        view['execution_scope'] = {key: scope[key] for key in keys if key in scope}
        if policy := scope.get('workflow_config'):
            view['execution_scope']['workflow_config'] = {key: policy[key] for key in (
                'landing', 'require_remote_preview') if key in policy}
        from ..workflows.development import builtin_pipeline
        if builtin_pipeline.enabled(snapshot) and (target := builtin_pipeline.release_target(snapshot)):
            view['execution_scope']['release_branch'] = target
    if workspace := snapshot.get('workspace'):
        view['workspace'] = {key: workspace[key] for key in ('repo_dir', 'base_sha', 'worktree')}
    for node in snapshot['definition']['tasks']:
        state = snapshot['task_states'][node['id']]
        if state in 'CS':
            continue
        task = node['task']
        guide = '\n\n'.join(part for part in (task['guide'], node['prompt']) if part)
        version = _guide_version(node['id'], task['title'], guide, task['tools'])
        task_view: dict[str, Any] = {**view, 'task_name': node['id'], 'title': task['title'], 'state': state,
                     'guide': guide, 'guide_version': version, 'task_tools': list(task['tools']),
                     'next': 'none'}
        control = snapshot['control']
        claim: dict[str, Any] = control['claims'].get(node['id']) or {}
        waiting: dict[str, Any] = control.get('await') or {}
        if state == 'Q' and (operation_id := waiting.get('operation_id')):
            task_view['waiting_operation_id'] = operation_id
        if control.get('session_ended'):
            task_view.pop('guide', None)
            return task_view
        claimable = state == 'P' and not claim
        running = (state == 'R' and claim.get('claim_id')
                   and claim.get('binding_id') == control['binding']['binding_id'])
        if control['execution_allowed'] is True and (claimable or running):
            if node['hint']:
                task_view['hint'] = node['hint']
            if claimable:
                task_view.update(next='claim', next_call={
                    'name': 'evolis_checkout', 'arguments': {'task_name': node['id'], 'action': 'claim'},
                })
        elif (state == 'B' and control['execution_allowed'] is True and claim.get('claim_id')
              and claim.get('binding_id') == control['binding']['binding_id']
              and (blocker := _blocker_view(snapshot, node['id'], claim, control['binding']['binding_id']))):
            task_view.update(next={'human_reply': 'wait_for_human_reply', 'interaction_wait': 'interaction_wait'}.get(
                blocker['kind'], 'clarify_blocker'),
                             blocker=blocker)
        return task_view
    return {**view, 'state': 'S', 'next': 'logout'}


def run_view(snapshot: Any, *, registry: WorkflowRegistry | None = None) -> dict[str, Any]:
    """Project a Run; an optional guide hook appends text to the frozen task guide."""
    view = _view(snapshot)
    if (registry is not None and 'guide' in view and snapshot['control']['execution_allowed'] is True
            and (hook := registry.hooks(snapshot['definition']['id']).guide_fragment) is not None
            and (fragment := hook(deepcopy(snapshot), deepcopy(view)))):
        view['guide'] = '\n\n'.join(filter(None, (view['guide'], fragment)))
        view['guide_version'] = _guide_version(view['task_name'], view['title'], view['guide'], view['task_tools'])
    return view


class SessionBinding:
    def __init__(self, profile_root: str | Path, *, entry_planner: EntryPlanner | None = None,
                 registry: WorkflowRegistry | None = None, config_store: ConfigStore | None = None):
        self.profile_root = Path(profile_root)
        self.store = RunStore(profile_root)
        self.config = config_store if config_store is not None else ConfigStore(self.profile_root)
        self._entry_planner = entry_planner
        self.registry = registry
        self._view = partial(run_view, registry=registry)
        # Host-only logout tickets, protected by the Profile binding lock.
        self._logged_out: dict[str, _LoggedOutIssue] = {}

    def _owned(self, caller):
        matches = []
        for snapshot in self.store.list_runs():
            try:
                require_controller(snapshot, caller)
            except ControlDenied:
                continue
            matches.append(snapshot)
        if len(matches) > 1:
            raise ControlDenied('Conflicting Run bindings; no Run can be controlled.')
        return matches

    def bound_run(self, caller):
        current = self._owned(caller)
        if not current:
            raise ControlDenied('This session has no bound Run.')
        snapshot = current[0]
        if not snapshot['control']['binding']['session_key']:
            raise ControlDenied('Reconnect the designated Session before using the Run.')
        return snapshot

    def guide_context(self, caller, *, operator_fallback=False):
        """Build Turn guidance from the current authorized committed snapshot only."""
        matches = self._owned(caller)
        if (not matches or matches[0]['control']['execution_allowed'] is not True
                or not matches[0]['control']['binding']['session_key']):
            return None
        return self._guide_context(matches[0], operator_fallback=operator_fallback)

    def _guide_context(self, snapshot, *, operator_fallback=False):
        view = self._view(snapshot)
        if operator_fallback and view['next'] == 'wait_for_human_reply':
            view['next'] = 'operator_unblock'
        # Do not inject filesystem paths or internal authority data into the prompt.
        view.pop('workspace', None)
        return json.dumps({'revision': snapshot['revision'], **view}, ensure_ascii=False)

    def resume_human_reply(self, caller, turn_id, submission_id, *, expected=None):
        """Host-only path; returning to R is not a verifier verdict or approval."""
        snapshot = self.bound_run(caller)
        if expected is not None and expected != (snapshot['run_id'], snapshot['revision']):
            return  # Never apply the reply to a blocker that changed after admission.
        control = require_controller(snapshot, caller)
        if control.get('execution_allowed') is not True or not turn_id or not submission_id:
            return
        require_current_turn(self.store, snapshot, turn_id)
        binding_id = control['binding']['binding_id']
        reply_id = sha256(submission_id.encode('utf-8')).hexdigest()
        if any(d['kind'] == 'human_reply_resumed' and (d.get('reply_id') == reply_id or d.get('turn_id') == turn_id)
               for d in snapshot['decisions']):
            return
        for task, claim in control['claims'].items():
            if snapshot['task_states'][task] != 'B' or claim.get('binding_id') != binding_id:
                continue
            wait = active_block(snapshot, task, claim['claim_id'], binding_id)
            if not wait or wait.get('turn_id') == turn_id or not ordinary_block(snapshot, wait):
                return
            committed = self.store.commit(snapshot['run_id'], expected_revision=snapshot['revision'], task_states={task: 'R'},
                                          decision={'kind': 'human_reply_resumed', 'task_name': task, 'binding_id': binding_id,
                                                    'claim_id': claim['claim_id'], 'turn_id': turn_id, 'reply_id': reply_id,
                                                    'observed_at': datetime.now(timezone.utc).isoformat(),
                                                    'blocked_call_id': wait.get('call_id'), 'from': 'B', 'to': 'R'})
            return self._guide_context(committed)

    def list(self, caller, instance):
        if instance == 'workflow':
            return {'workflows': list_workflow_ids(self.profile_root)}
        if instance == 'workflow_run':
            return {'runs': [self._view(run) for run in self._owned(caller)]}
        raise ValueError('instance must be workflow or workflow_run.')

    def run(self, caller: Caller, args: dict[str, Any], registry: CapabilityRegistry, *,
            expected_issue: dict[str, Any] | None = None, human_issue: bool = False) -> dict[str, Any]:
        entry = set(args) & {'workflow_name', 'run_id', 'issue_url'}
        from ..workflows.release_promote.release_promotion import WORKFLOW as PROMOTION
        promotion_issue = entry == {'workflow_name', 'issue_url'} and args['workflow_name'] == PROMOTION
        if ((len(entry) != 1 and not promotion_issue)
                or set(args) - entry - {'repository', 'release_branch', 'review_only', 'summary'}
                or 'run_id' in entry and set(args) - {'run_id', 'summary'}):
            raise ValueError('Supply workflow_name, issue_url or run_id (or workflow_name with issue_url for promotion). '
                             'Summary is optional; repository/release_branch are only for a new Run.')
        if promotion_issue and not human_issue:
            raise ControlDenied('Promotion by issue requires a host-confirmed issue reference.')
        if not caller.session_key or not caller.session_id:
            raise ControlDenied('A confirmed host session and delivery route are required.')
        summary = normalize_summary(args['summary']) if 'summary' in args else None
        with self.store.binding_lock():
            current = self._owned(caller)
            if 'run_id' in args:
                if summary is not None:
                    if (not current or args['run_id'] != current[0]['run_id']
                            or current[0]['control']['binding']['session_key'] != caller.session_key):
                        raise ControlDenied('Only the connected controller may update the bound Run summary.')
                    snapshot = current[0]
                    control = snapshot['control']
                    if (control.get('execution_allowed') is not True or control.get('session_ended')
                            or terminal_state(snapshot)):
                        raise ControlDenied('Only an active, nonterminal Run can update its summary.')
                    if snapshot.get('summary') != summary:
                        snapshot = self.store.commit(snapshot['run_id'], expected_revision=snapshot['revision'],
                                                     task_states={}, decision={'kind': 'run_summary_updated'},
                                                     summary=summary)
                    return {key: snapshot[key] for key in ('run_id', 'revision', 'summary')}
                if not current or args['run_id'] != current[0]['run_id']:
                    raise ControlDenied('Only the current controller may reconnect. Use the local operator CLI for takeover.')
                snapshot = current[0]
                control = require_controller(snapshot, caller)
                if control['binding']['session_key'] != caller.session_key:
                    control['binding']['session_key'] = caller.session_key
                    control.pop('session_ended', None)
                    snapshot = self.store.commit(snapshot['run_id'], expected_revision=snapshot['revision'],
                                                 task_states={}, decision={'kind': 'route_refresh'}, control=control)
                view = self._view(snapshot)
                if control['execution_allowed'] is not True:
                    view.pop('guide', None)
                    view.update(execution_allowed=False, next='none')
                return view
            if current:
                raise ControlDenied('This session already controls a Run. Log out before creating another.')
            return self._create(caller, args, registry, expected_issue=expected_issue,
                                human_issue=human_issue)

    def _create(self, caller: Caller, args: dict[str, Any], registry: CapabilityRegistry, *,
                expected_issue: dict[str, Any] | None = None, human_issue: bool = False) -> dict[str, Any]:
        """Create under binding_lock, for either normal intake or a host-authorized reopen."""
        summary = normalize_summary(args['summary']) if 'summary' in args else None
        binding_id = uuid4().hex
        control = {'binding': {'session_id': caller.session_id, 'session_key': caller.session_key,
                               'binding_id': binding_id}, 'execution_allowed': True, 'claims': {}}
        planner = self._plan_entry if self._entry_planner is None else self._entry_planner
        plan = bind_entry(planner(args, summary, expected_issue=expected_issue), self.registry)
        if plan.development_issue:
            control['development_issue'] = plan.development_issue  # Legacy intake/Checkout route.
            if human_issue:
                control['human_issue_entry'] = {'binding_id': binding_id, 'ref': args['issue_url']}
        snapshot = self.store.create(plan.workflow, registry, control=control, execution_scope=plan.scope,
                                     workspace_selection=plan.workspace_selection, summary=plan.summary)
        self._logged_out.pop(caller.session_id, None)
        return {**self._view(snapshot), **({'summary': plan.summary} if plan.summary is not None else {}),
                **({'repository_resolution': plan.repository_resolution} if plan.repository_resolution else {})}

    def _plan_entry(self, args: dict[str, Any], summary: str | None, *,
                    expected_issue: dict[str, Any] | None = None) -> EntryPlan:
        from ..connectors.git.workspace import EVOLIS_REPO, WorkspaceError
        from ..workflows.development.builtin_pipeline import freeze_scope
        from ..workflows.development.development_entry import LOCAL_WORKFLOW, WORKFLOWS, development_selection
        from ..workflows.release_promote.release_promotion import WORKFLOW as PROMOTION, source_run_for_issue
        from .config.project_context import freeze_project_context, load_projects, pin_project_registry

        services = EntryServices(
            development_workflows=(*WORKFLOWS, LOCAL_WORKFLOW), promotion_workflow=PROMOTION,
            promotion_repository=EVOLIS_REPO,
            select_development=cast(Callable[..., tuple[Any, str, object, dict[str, Any] | None]],
                                    development_selection),
            load_projects=cast(Callable[[Path], Any], load_projects),
            freeze_scope=cast(Callable[..., dict[str, Any]], freeze_scope),
            freeze_project=cast(Callable[..., Any], freeze_project_context),
            promotion_source=partial(cast(Callable[[RunStore, dict[str, Any]], Any], source_run_for_issue), self.store),
            normalize_summary=cast(Callable[..., str | None], normalize_summary),
            load_effective=cast(Callable[..., dict[str, Any]], load_effective), workspace_error=WorkspaceError,
        )
        # Routing and policy fallback must see the same admitted registry generation.
        with pin_project_registry(self.profile_root, self.config.pin().project_registry()):
            return plan_entry(self.profile_root, services, args, summary, expected_issue=expected_issue)

    def reopen_candidate(self, caller: Caller, turn_id: str | None) -> _LoggedOutIssue | None:
        """Capture only the opportunity already available at human input admission."""
        with self.store.binding_lock():
            return self._reopen_candidate(caller, turn_id)

    def _reopen_candidate(self, caller: Caller, turn_id: str | None) -> _LoggedOutIssue | None:
        ticket = self._logged_out.get(caller.session_id)
        if ticket and turn_id and turn_id != ticket.logout_turn and caller.session_key == ticket.session_key:
            return ticket
        return None

    def reopen(self, caller: Caller, registry: CapabilityRegistry, *, turn_id: str | None,
               candidate: _LoggedOutIssue | None) -> dict[str, Any]:
        """Host-only: arguments cannot supply or override the issue, repo or release target."""
        with self.store.binding_lock():
            if (candidate is None or candidate != self._reopen_candidate(caller, turn_id)
                    or self._owned(caller)):
                raise ControlDenied('There is no eligible Run just logged out by this session.')
            source = self.store.read(candidate.run_id)
            if source['revision'] != candidate.revision or source['decisions'][-1]['kind'] != 'logout':
                raise ControlDenied('The logged-out Run changed; start from a fresh issue reference.')
            scope = source['execution_scope']
            mode = {'review_only': True} if 'review_only' in scope and scope['review_only'] is True else {}
            return self._create(caller, {'issue_url': source['control']['human_issue_entry']['ref'],
                                         'repository': scope['repository'], **mode}, registry,
                                expected_issue=scope['issue'], human_issue=True)

    def takeover(self, run_id, session_id, *, expected_revision):
        """Operator-only takeover; the target Hermes session supplies its route on reconnect."""
        if not isinstance(session_id, str) or not session_id.strip() or session_id == 'unknown':
            raise ValueError('A target Hermes Session ID is required.')
        with self.store.binding_lock():
            snapshot = self.store.read(run_id)
            if snapshot['revision'] != expected_revision:
                raise RunConflictError('Run changed; inspect its latest revision before taking over.')
            if terminal_state(snapshot) == 'cancelled':
                raise ControlDenied('A cancelled Run cannot be taken over.')
            control = snapshot.get('control') or {}
            old = control.get('binding') or {}
            last = snapshot['decisions'][-1] if snapshot['decisions'] else {}
            released = (last.get('recoverable_claims') if not old and last.get('kind') == 'logout'
                        and control.get('execution_allowed') is False else None)
            if released is None and (control.get('execution_allowed') is not True or not old.get('binding_id')):
                raise ControlDenied('Run is stopped or unbound; takeover does not grant execution permission.')
            if terminal_state(snapshot):
                raise ControlDenied('A terminal Run cannot be taken over.')
            if old.get('session_id') == session_id:
                raise ControlDenied('Use reconnect for the current main Session.')
            waiting = (control.get('await') or {}).get('operation_id')
            if waiting and any(row['kind'] == 'external_operation_started'
                               and row.get('operation_id') == waiting
                               and snapshot['task_states'].get(row.get('task_name')) == 'Q'
                               for row in snapshot['decisions']):
                raise ControlDenied('A waiting provider operation cannot transfer to another Session; reconnect the original Session.')
            if self._owned(Caller(session_id, '')):
                raise ControlDenied('The target Session already controls another Run.')
            binding_id = uuid4().hex
            new_claims = {task: {'claim_id': uuid4().hex, 'binding_id': binding_id}
                          for task, state in snapshot['task_states'].items() if state == 'R'}
            # Transfer ordinary blockers, not native forms tied to the old claim.
            for task, claim in control['claims'].items():
                if snapshot['task_states'][task] == 'B' and claim.get('binding_id') == old['binding_id']:
                    wait = active_block(snapshot, task, claim['claim_id'], old['binding_id'])
                    if wait and ordinary_block(snapshot, wait):
                        new_claims[task] = {'claim_id': uuid4().hex, 'binding_id': binding_id,
                                            'inherited_block_revision': snapshot['decisions'].index(wait) + 1}
            if released is not None:
                for task, revision in released.items():
                    new_claims[task] = {'claim_id': uuid4().hex, 'binding_id': binding_id,
                                        'inherited_block_revision': revision}
            control = {**control, 'claims': new_claims, 'delegations': {},
                       'binding': {'session_id': session_id, 'session_key': '', 'binding_id': binding_id}}
            if released is not None:
                control['execution_allowed'] = True
            control.pop('session_ended', None)
            if waiting := control.get('await'):
                control['await'] = {'operation_id': waiting['operation_id']}
            updated = self.store.commit(run_id, expected_revision=expected_revision, task_states={},
                                        control=control, decision={
                'kind': 'run_takeover', 'source': 'local_cli',
                'observed_at': datetime.now(timezone.utc).isoformat(),
                'previous_binding_id': old.get('binding_id', last.get('binding_id')), 'binding_id': binding_id,
                'session_id': session_id,
            })
            self._logged_out.pop(session_id, None)
            return {'run_id': run_id, 'revision': updated['revision'], 'session_id': session_id,
                    'session_connection': 'reconnect_required'}

    def operation(self, caller, operation_id):
        return self.store.operation_receipt(self.bound_run(caller), operation_id)

    def finalize_session(self, session_id, *, reason=None):
        """Detach the route of an ended host session without adjudicating its Tasks."""
        if not isinstance(session_id, str) or not session_id.strip() or session_id == 'unknown':
            return
        matches = self._owned(Caller(session_id, ''))
        if not matches:
            return
        run_id = matches[0]['run_id']
        binding_id = matches[0]['control']['binding']['binding_id']
        if not isinstance(reason, str) or not re.fullmatch(r'[a-z][a-z0-9_-]{0,47}', reason):
            reason = 'unknown'
        with self.store.binding_lock():
            for _ in range(8):
                snapshot = self.store.read(run_id)
                control = snapshot.get('control') or {}
                binding = control.get('binding') or {}
                if (binding.get('session_id') != session_id or binding.get('binding_id') != binding_id
                        or control.get('session_ended') or terminal_state(snapshot)):
                    return
                # Do not advance the stop fence: durable waits still belong to this binding.
                ended: dict[str, str | bool] = {'reason': reason, 'observed_at': datetime.now(timezone.utc).isoformat()}
                profile = local_route_profile(binding['session_key'])
                if profile is not None:
                    ended['local_wake'] = True
                    ended['local_profile'] = profile
                binding['session_key'] = ''
                control['session_ended'] = ended
                try:
                    self.store.commit(run_id, expected_revision=snapshot['revision'], task_states={},
                                      decision={'kind': 'session_ended', 'source': 'hermes_hook',
                                                'reason': reason, 'observed_at': ended['observed_at']},
                                      control=control)
                except RunConflictError:
                    continue
                return
        raise RunConflictError(f'Run {run_id} changed repeatedly; session end was not committed.')

    def logout(self, caller, *, turn_id=None):
        with self.store.binding_lock():
            current = self._owned(caller)
            if not current:
                raise ControlDenied('This session has no bound Run.')
            snapshot = self.bound_run(caller)
            if any(state in ('R', 'Q') for state in snapshot['task_states'].values()):
                raise ControlDenied('Submit the running task result before logging out.')
            control = snapshot['control']
            binding = control['binding']
            binding_id = binding['binding_id']
            decision = {'kind': 'logout', 'binding_id': binding_id, 'tool_name': 'evolis_logout'}
            if turn_id is not None:
                decision['turn_id'] = turn_id
            if control.get('execution_allowed') is True and not terminal_state(snapshot):
                recoverable = {}
                for task, state in snapshot['task_states'].items():
                    if state != 'B':
                        continue
                    claim = control['claims'].get(task) or {}
                    wait = active_block(snapshot, task, claim.get('claim_id'), binding_id)
                    if not wait or not ordinary_block(snapshot, wait):
                        break  # Never transfer a native approval to another session.
                    recoverable[task] = snapshot['decisions'].index(wait) + 1
                else:
                    decision['recoverable_claims'] = recoverable
            committed = self.store.commit(snapshot['run_id'], expected_revision=snapshot['revision'], task_states={},
                              decision=decision,
                              control={**control, 'binding': None, 'execution_allowed': False, 'claims': {}})

            self._logged_out.pop(caller.session_id, None)
            if (turn_id and binding['session_key'] == caller.session_key
                    and (control.get('human_issue_entry') or {}).get('binding_id') == binding['binding_id']):
                self._logged_out[caller.session_id] = _LoggedOutIssue(
                    snapshot['run_id'], committed['revision'], caller.session_key, turn_id)
            return {'run_id': snapshot['run_id'], 'unbound': True}
