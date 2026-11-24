"""Versioned JSON-compatible read models shared by CLI and local Web consumers."""

from dataclasses import asdict
import json
from pathlib import Path

from .run_events import read_observations
from .run_store import RunStore
from .workflow import list_workflow_ids, read_workflow_definition


class QueryNotFound(LookupError):
    """A requested record does not exist, rather than a recorded failure."""


def _view(name, **fields):
    return {'schema': f'evolis.query.{name}/v1', **fields}


def _summary(run):
    states = run['task_states']
    active = next((node['id'] for node in run['definition']['tasks']
                   if states[node['id']] not in ('C', 'S')), None)
    control = run.get('control') or {}
    binding = control.get('binding') or {}
    return dict(run_id=run['run_id'], workflow_id=run['definition']['id'],
                revision=run['revision'], state=states[active] if active is not None else 'S',
                created_at=run.get('created_at'), current_task=active, task_states=states,
                session_id=binding.get('session_id'),
                execution_allowed=control.get('execution_allowed'))


def _decisions(run, task_name=None):
    return [{**record, 'revision': revision}
            for revision, record in enumerate(run['decisions'], 1)
            if task_name is None or record.get('task_name') == task_name]


class Queries:
    """Read a Profile without host configuration, locks or any writer calls."""

    def __init__(self, profile_root: str | Path):
        self.root = Path(profile_root).expanduser().resolve()
        self.store = RunStore(self.root)

    def workflow_list(self):
        return _view('workflow_list', workflows=list_workflow_ids(self.root))

    def workflow_show(self, workflow_id):
        # Normalize dataclass tuples exactly like the Run definition projection.
        definition = read_workflow_definition(self.root, workflow_id)
        data = asdict(definition)
        if data['workspace'] is None:
            data.pop('workspace')  # Match the frozen non-Git v1 definition shape.
        return _view('workflow', definition=json.loads(json.dumps(data)),
                     capability_check='not_performed')

    def run_list(self):
        return _view('run_list', runs=[_summary(run) for run in self.store.list_runs()])

    def run_snapshot(self, run_id):
        """Legacy local CLI output, not the versioned Web read model."""
        try:
            return self.store.read(run_id)
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise QueryNotFound(f'Run {run_id} not found') from exc

    def run_show(self, run_id):
        run = self.run_snapshot(run_id)
        workspace = run.get('workspace') or {}
        return _view('run', **_summary(run), definition=run['definition'], decisions=_decisions(run),
                     base_sha=workspace.get('base_sha'))

    @staticmethod
    def _task(run, task_name):
        for task in run['definition']['tasks']:
            if task['id'] == task_name:
                return task
        raise QueryNotFound(f'Task {task_name!r} not found in Run {run["run_id"]}')

    def task_show(self, run_id, task_name):
        run = self.run_snapshot(run_id)
        task = self._task(run, task_name)
        decisions = _decisions(run, task_name)
        latest = decisions[-1] if decisions else None
        submission = next((decision for decision in reversed(decisions)
                           if decision.get('kind') == 'checkout' and decision.get('action') != 'claim'), None)
        state = run['task_states'][task_name]
        summary = (f'{state} · {latest["action"]} ({latest["from"]} → {latest["to"]})'
                   if latest and latest.get('kind') == 'checkout' else f'{state} · no Checkout recorded')
        return _view('task', run_id=run_id, revision=run['revision'], task_name=task_name,
                     state=state, definition=task, summary=summary, latest_decision=latest,
                     submission_revision=submission['revision'] if submission else None,
                     metadata=submission.get('metadata') if submission else None,
                     evidence=submission.get('evidence') if submission else None,
                     decisions=decisions)

    def events(self, run_id, task_name=None):
        run = self.run_snapshot(run_id)
        if task_name is not None:
            self._task(run, task_name)
        events = []
        if initial := run.get('initial_binding'):
            events.append({'source': 'evolis', 'kind': 'bind', 'revision': 0, 'task_name': None,
                           'observed_at': None, **initial})
        for decision in _decisions(run):
            if decision.get('kind') in ('checkout', 'route_refresh', 'logout', 'run_stop', 'run_resume', 'run_takeover'):
                events.append({'source': 'evolis', 'kind': decision['kind'],
                               'revision': decision['revision'], 'task_name': decision.get('task_name'),
                               'observed_at': decision.get('observed_at'), 'decision': decision})
        # Only correlate by the observed binding, turn and tool call ID. In
        # particular, never attribute a late result to a newly running Task.
        starts = {}
        for hook in read_observations(self.store, run):
            if hook['kind'] != 'hook':
                events.append(hook)
                continue
            key = tuple(hook.get(k) for k in ('binding_id', 'turn_id', 'tool_call_id'))
            if all(part and part != 'unknown' for part in key):
                if hook['hook'] == 'pre_tool_call':
                    starts[key] = hook['task_name'] if key not in starts else None
                if hook['hook'] == 'post_tool_call':
                    hook['task_name'] = starts.get(key)
            elif hook['hook'] == 'post_tool_call':
                hook['task_name'] = None
            events.append(hook)
        events.sort(key=lambda event: event['revision'])  # Stable: decision before observations of that revision.
        if task_name is not None:
            events = [event for event in events if event['task_name'] == task_name]
        return _view('events', run_id=run_id, revision=run['revision'], task_name=task_name, events=events)
