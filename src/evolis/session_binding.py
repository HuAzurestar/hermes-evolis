"""Profile-local Run control. Only the host adapter constructs a Caller."""

from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4

from .run_events import continuation_revoked, read_observations
from .run_store import RunStore
from .workflow import list_workflow_ids


class ControlDenied(ValueError):
    """This call has no authority to perform the requested operation."""


@dataclass(frozen=True)
class Caller:
    session_id: str
    session_key: str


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
    """Check a checkout or subsequent task action on the revision to be committed.

    Omit claim_id only for the initial claim of a P task. For existing tasks,
    use the server-held claim identity tied to this generation of the binding.
    Commit with expected_revision from this snapshot; recheck after a conflict.
    """
    control = require_controller(snapshot, caller)
    if control.get('execution_allowed') is not True:
        raise ControlDenied('Run execution is not permitted.')
    state = snapshot['task_states'].get(task_id)
    claim = control.get('claims', {}).get(task_id) or {}
    if claim_id is None:
        if state == 'P' and not claim:
            return
    elif (state == 'R' and claim_id and claim.get('claim_id') == claim_id
          and claim.get('binding_id') == control['binding']['binding_id']):
        return
    raise ControlDenied('The task is not claimable or the current claim is invalid.')


def _view(snapshot):
    view = {'run_id': snapshot['run_id'], 'workflow_name': snapshot['definition']['id']}
    if workspace := snapshot.get('workspace'):
        view['workspace'] = {key: workspace[key] for key in ('repo_dir', 'base_sha', 'worktree')}
    for node in snapshot['definition']['tasks']:
        state = snapshot['task_states'][node['id']]
        if state in 'CS':
            continue
        task = node['task']
        guide = '\n\n'.join(part for part in (task['guide'], node['prompt']) if part)
        version_data = [node['id'], task['title'], guide, task['tools']]
        version = sha256(json.dumps(version_data, ensure_ascii=True).encode('ascii')).hexdigest()
        task_view = {**view, 'task_name': node['id'], 'title': task['title'], 'state': state,
                     'guide': guide, 'guide_version': version, 'task_tools': list(task['tools']),
                     'next': 'none'}
        control = snapshot['control']
        claim = control['claims'].get(node['id']) or {}
        if state == 'Q' and (operation_id := (control.get('await') or {}).get('operation_id')):
            task_view['waiting_operation_id'] = operation_id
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
        return task_view
    return {**view, 'state': 'S', 'next': 'logout'}


class SessionBinding:
    def __init__(self, profile_root):
        self.profile_root = Path(profile_root)
        self.store = RunStore(profile_root)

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
        return current[0]

    def guide_context(self, caller):
        """Build Turn guidance from the current authorized committed snapshot only."""
        matches = self._owned(caller)
        if not matches or matches[0]['control']['execution_allowed'] is not True:
            return None
        snapshot = matches[0]
        view = _view(snapshot)
        # Do not inject filesystem paths or internal authority data into the prompt.
        view.pop('workspace', None)
        return json.dumps({'revision': snapshot['revision'], **view}, ensure_ascii=False)

    def list(self, caller, instance):
        if instance == 'workflow':
            return {'workflows': list_workflow_ids(self.profile_root)}
        if instance == 'workflow_run':
            return {'runs': [_view(run) for run in self._owned(caller)]}
        raise ValueError('instance must be workflow or workflow_run.')

    def run(self, caller, args, registry):
        if set(args) not in ({'workflow_name'}, {'run_id'}):
            raise ValueError('Supply exactly one of workflow_name or run_id.')
        if not caller.session_key or not caller.session_id:
            raise ControlDenied('A confirmed host session and delivery route are required.')
        with self.store.binding_lock():
            current = self._owned(caller)
            if 'run_id' in args:
                # This is an explicit reconnect of the same controller, not a takeover.
                if not current or args['run_id'] != current[0]['run_id']:
                    raise ControlDenied('Only the current controller may reconnect. Takeover is not available.')
                snapshot = current[0]
                control = require_controller(snapshot, caller)
                if control['binding']['session_key'] != caller.session_key:
                    control['binding']['session_key'] = caller.session_key
                    snapshot = self.store.commit(snapshot['run_id'], expected_revision=snapshot['revision'],
                                                 task_states={}, decision={'kind': 'route_refresh'}, control=control)
                return _view(snapshot)
            if current:
                raise ControlDenied('This session already controls a Run. Log out before creating another.')
            control = {'binding': {'session_id': caller.session_id, 'session_key': caller.session_key,
                                   'binding_id': uuid4().hex},
                       'execution_allowed': True, 'claims': {}}
            return _view(self.store.create(args['workflow_name'], registry, control=control))

    def logout(self, caller):
        with self.store.binding_lock():
            current = self._owned(caller)
            if not current:
                raise ControlDenied('This session has no bound Run.')
            snapshot = current[0]
            if any(state in ('R', 'Q') for state in snapshot['task_states'].values()):
                raise ControlDenied('Submit the running task result before logging out.')
            self.store.commit(snapshot['run_id'], expected_revision=snapshot['revision'], task_states={},
                              decision={'kind': 'logout'},
                              control={**snapshot['control'], 'binding': None, 'execution_allowed': False, 'claims': {}})
            return {'run_id': snapshot['run_id'], 'unbound': True}
