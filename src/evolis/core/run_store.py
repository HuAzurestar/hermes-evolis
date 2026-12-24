"""Local Run snapshots. The committed JSON file is the only read source."""

from collections.abc import Mapping
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import asdict
from datetime import datetime, timezone
import errno
import json
import os
from pathlib import Path
import re
import tempfile
import time
import unicodedata
from typing import Any, cast
from uuid import uuid4
from .workflow import SCHEMA_V1, CapabilityRegistry, load_workflow
from ..connectors.git.workspace import create_workspace, discard_workspace
from ..storage.train_events import notify_run_published  # noqa: TID252 - relocatable Hermes payload
from ..storage.rollups import installed_version  # noqa: TID252 - relocatable Hermes payload
_SCHEMA = 'evolis.run/v1'
_TASK_STATES = frozenset('CPRQBEFS')
SUMMARY_LIMIT = 160

def normalize_summary(value, *, truncate=False):
    """Keep display metadata short and single-line, independent of Task text."""
    if isinstance(value, str):
        value = ' '.join(value.split())
        if truncate:
            value = value[:SUMMARY_LIMIT].rstrip()
        if value and len(value) <= SUMMARY_LIMIT and not any(
                unicodedata.category(char) in ('Cc', 'Cs') for char in value):
            return value
    if truncate:
        return None
    raise ValueError(f'Summary must be non-empty plain text of at most {SUMMARY_LIMIT} characters.')

class RunConflictError(ValueError):
    """A decision was based on an older committed Run revision."""


@contextmanager
def _writer_lock(path: Path):
    # Lock a stable inode (never the snapshot); the OS releases it when the handle closes.
    with path.open('a+b') as lock:
        if os.name == 'nt':
            import msvcrt

            deadline = time.monotonic() + 10
            while True:
                try:
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN):
                        raise
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f'Run writer lock timed out: {path}') from exc
                    time.sleep(0.02)
        else:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield

def _replace(source, destination):
    # A normal Windows reader can briefly prevent replacement while its handle
    # is open. If the sharing violation persists, fail without changing state.
    deadline = time.monotonic() + 1
    while True:
        try:
            os.replace(source, destination)
            return
        except PermissionError as exc:
            if getattr(exc, 'winerror', None) not in (5, 32) or time.monotonic() >= deadline:
                raise
            time.sleep(0.02)

def _publish(path: Path, snapshot: Any) -> None:
    data = (json.dumps(snapshot, ensure_ascii=False, allow_nan=False, indent=2) + '\n').encode('utf-8')
    staging = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.run-', suffix='.tmp',
                                         delete=False) as draft:
            staging = Path(draft.name)
            draft.write(data)
            draft.flush()
            os.fsync(draft.fileno())
        _replace(staging, path)  # The only publication point; no in-place writes.
    except BaseException:
        if staging is not None:
            with suppress(OSError):
                staging.unlink()
        raise

publish_json, writer_lock = _publish, _writer_lock

def _validate_states(nodes, states):
    if not isinstance(states, dict) or states.keys() != {node['id'] for node in nodes}:
        raise ValueError('task states must match the Run definition')
    for node in nodes:
        task_id = node['id']
        status = states[task_id]
        if not isinstance(status, str) or status not in _TASK_STATES:
            raise ValueError(f'invalid state for task {task_id!r}: {status!r}')
        locked = any(states[predecessor] != 'S' for predecessor in node['rely'])
        if (status == 'C') != locked:
            raise ValueError(f'task {task_id!r} state {status!r} conflicts with its dependencies')

def _check_execution_revision(snapshot: dict[str, Any], expected_revision: int | None,
                              terminal: str | None, action: str) -> None:
    if expected_revision is not None and (snapshot['revision'] != expected_revision or terminal):
        raise RunConflictError('Run changed or is already terminal.')
    if terminal == 'cancelled':
        raise ValueError(f'Cannot {action} a cancelled Run.')
def _apply_provider_resume_fence(snapshot: dict[str, Any], control: dict[str, Any], stop_revision: Any) -> None:
    if waiting := control.get('await'):
        binding = control['binding']
        for row in reversed(snapshot['decisions']):
            if (row['kind'] == 'external_operation_started'
                    and row.get('operation_id') == waiting.get('operation_id')
                    and row.get('binding_id') == binding['binding_id']
                    and row.get('session_id') == binding['session_id']
                    and snapshot['task_states'].get(row.get('task_name')) == 'Q'):
                claim: Any = control.get('claims', {}).get(row['task_name']) or {}
                if (claim.get('binding_id') == binding['binding_id']
                        and claim.get('claim_id') == row.get('claim_id')):
                    # Authorize a provider read, never a redispatch.
                    waiting['provider_resume_fence'] = stop_revision
                break
class RunStore:
    """Create, read and atomically update Runs beneath an explicit Profile root."""

    def __init__(self, profile_root: str | Path):
        self._profile = Path(profile_root).expanduser().resolve()
        self._runs = self._profile / 'evolis' / 'runs'

    def _path(self, run_id):
        if not isinstance(run_id, str) or not re.fullmatch(r'[0-9a-f]{32}', run_id):
            raise ValueError('invalid run_id: expected 32 lowercase hexadecimal characters')
        return self._runs / run_id / 'run.json'

    def list_runs(self, *, include_updated_at=False):
        """Yield committed snapshots only; abandoned staging files are not Runs."""
        try:
            entries = sorted(self._runs.iterdir())
        except FileNotFoundError:
            return
        for path in entries:
            if re.fullmatch(r'[0-9a-f]{32}', path.name):
                try:
                    yield self.read(path.name, include_updated_at=True) if include_updated_at else self.read(path.name)
                except (FileNotFoundError, NotADirectoryError):
                    continue  # Not yet published, or not a Run directory.

    @contextmanager
    def binding_lock(self):
        """Serialize profile-wide binding changes before acquiring any Run lock."""
        self._runs.mkdir(parents=True, exist_ok=True)
        with _writer_lock(self._runs / 'binding.lock'):
            yield

    def create(self, workflow_id: str, registry: CapabilityRegistry, *, control=None,
               execution_scope=None, workspace_selection=None, summary=None) -> dict:
        """Validate the template first, then freeze the resolved definition in a new Run."""
        if summary is not None:
            summary = normalize_summary(summary)
        graph_options = {}
        if workflow_id == 'math-paper':
            config = (execution_scope or {}).get('workflow_config') or {}
            if 'enable_paper_landing' in config:
                graph_options['paper_landing'] = config['enable_paper_landing']
            if config.get('mode') == 'paper_only':
                graph_options['paper_only'] = True
        definition = load_workflow(self._profile, workflow_id, registry, **graph_options)
        run_id = uuid4().hex
        path = self._path(run_id)
        snapshot = {
            'schema': _SCHEMA,
            'run_id': run_id,
            'revision': 0, 'evolis_version': installed_version() or '',
            # Normalize the resolved dataclasses and tuples to the on-disk form.
            'definition': json.loads(json.dumps(asdict(definition))),
            'task_states': {node.id: 'C' if node.rely else 'P' for node in definition.tasks},
            'decisions': [],
        }
        if summary is not None:
            snapshot['summary'] = summary
        if control is not None:
            snapshot['control'] = control
            if binding := control.get('binding'):
                snapshot['initial_binding'] = {key: binding[key] for key in ('session_id', 'binding_id')}
        if execution_scope is not None:
            snapshot['execution_scope'] = json.loads(json.dumps(execution_scope, allow_nan=False))
        if workspace_selection is not None and definition.workspace != 'git':
            raise ValueError('Repository selection requires a Git workflow.')
        path.parent.mkdir(parents=True)  # An existing Run ID is never overwritten.
        workspace = None
        try:
            # Exclusive mkdir reserves this ID. Writers cannot commit until
            # run.json is published, so creation does not need a writer.lock.
            if definition.workspace == 'git':
                workspace_options = {'nested': True} if definition.id == 'multica-github-development' else {}
                if workspace_selection is not None:
                    workspace_options['selection'] = workspace_selection
                workspace = snapshot['workspace'] = create_workspace(self._profile, run_id, **workspace_options)
            else:
                snapshot['definition'].pop('workspace')  # Retain the non-Git v1 shape.
            snapshot['created_at'] = datetime.now(timezone.utc).isoformat(timespec='microseconds')
            _publish(path, snapshot)
        except BaseException:
            if not path.exists():
                if workspace is not None:
                    discard_workspace(workspace)
                with suppress(OSError):
                    path.parent.rmdir()  # Only this attempt's empty reservation.
            raise
        from .trajectory.trajectory_business import record_revision
        record_revision(self._profile, snapshot)
        notify_run_published(self._profile, run_id)
        return snapshot
    def read(self, run_id: str, *, include_updated_at=False) -> dict:
        """Read one committed revision; never load live YAML, providers, or temp files."""
        path = self._path(run_id)
        try:
            with path.open('rb') as stream:
                snapshot = json.loads(stream.read().decode('utf-8'))
                if include_updated_at and 'updated_at' not in snapshot:
                    snapshot['updated_at'] = datetime.fromtimestamp(os.fstat(stream.fileno()).st_mtime, timezone.utc).isoformat()
            if (snapshot['schema'] != _SCHEMA or snapshot['run_id'] != run_id
                    or type(snapshot['revision']) is not int or snapshot['revision'] < 0
                    or snapshot['definition']['schema'] != SCHEMA_V1
                    or not isinstance(snapshot['decisions'], list)
                    or len(snapshot['decisions']) != snapshot['revision']):
                raise ValueError('invalid schema, identity or revision')
            _validate_states(snapshot['definition']['tasks'], snapshot['task_states'])
        except (ValueError, TypeError, KeyError) as exc:
            raise ValueError(f'invalid committed Run {path}: {exc}') from exc
        return snapshot

    @staticmethod
    def operation_receipt(snapshot, operation_id):
        """Reconcile by original operation ID from the committed journal only.

        Trusted adapters can journal external_operation_started/finished with
        operation_id and task_name; a handle on a start record is not a result.
        Task-tool calls use their existing call_id. Receipts never change state.
        """
        if not isinstance(operation_id, str) or not operation_id.strip():
            raise ValueError('An original operation ID is required.')
        kinds = {'task_tool_started': ('call_id', 'task_tool_finished'),
                 'external_operation_started': ('operation_id', 'external_operation_finished')}
        records = snapshot['decisions']
        abort = next((entry for entry in reversed(records) if entry['kind'] == 'run_abort_wait'
                      and entry.get('operation_id') == operation_id), None)
        if abort:
            return {'run_id': snapshot['run_id'], 'revision': snapshot['revision'],
                    'operation_id': operation_id, 'task_name': abort['task_name'], 'outcome': 'aborted',
                    'receipt': {key: abort[key] for key in ('status', 'reason', 'observed_at', 'remote_outcome')}}
        for entry in reversed(records):
            if entry['kind'] != 'await_operation' or entry.get('operation_id') != operation_id:
                continue
            finished = entry['status'] == 'finished'
            receipt = {key: entry[key] for key in ('child_state', 'result_hash', 'summary') if key in entry}
            return {'run_id': snapshot['run_id'], 'revision': snapshot['revision'],
                    'operation_id': operation_id, 'task_name': entry['task_name'],
                    'outcome': 'recorded' if finished else 'unknown',
                    **({'receipt': receipt} if finished else {})}
        for index, start in enumerate(records):
            if start['kind'] not in kinds:
                continue
            key, terminal = kinds[start['kind']]
            if start.get(key) != operation_id:
                continue
            identity = ('task_name', 'claim_id', 'binding_id')
            result = next((d for d in records[index + 1:] if d['kind'] == terminal
                           and d.get(key) == operation_id
                           and all(d.get(field) == start.get(field) for field in identity)), None)
            response = {'run_id': snapshot['run_id'], 'revision': snapshot['revision'],
                        'operation_id': operation_id, 'task_name': start['task_name'],
                        'outcome': 'recorded' if result else 'unknown'}
            if result:
                response['receipt'] = {field: result[field] for field in (
                    'status', 'result', 'experiment_result', 'multica_failure', 'git_failure', 'late_after_stop',
                    'late_after_takeover') if field in result}
            return response
        return {'run_id': snapshot['run_id'], 'revision': snapshot['revision'],
                'operation_id': operation_id, 'outcome': 'unknown'}

    def abort_wait(self, run_id, task_name, operation_id, *, expected_revision: int, reason):
        """Revoke the exact local Q reservation; never adjudicate or cancel remote work."""
        from .session_binding import terminal_state

        if type(expected_revision) is not int or expected_revision < 0:
            raise ValueError('expected_revision must be a non-negative integer')
        if not isinstance(operation_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', operation_id):
            raise ValueError('An original wait operation ID is required.')
        try:
            reason = normalize_summary(reason)
        except ValueError:
            raise ValueError(f'Abort reason must be non-empty plain text of at most {SUMMARY_LIMIT} characters.') from None
        with self.binding_lock():
            snapshot = self.read(run_id)
            if snapshot['revision'] != expected_revision:
                raise RunConflictError('Run changed; inspect the current wait before aborting it.')
            control = snapshot.get('control') or {}
            binding = control.get('binding') or {}
            current = next((node['id'] for node in snapshot['definition']['tasks']
                            if snapshot['task_states'][node['id']] not in ('C', 'S')), None)
            if (terminal_state(snapshot) or current != task_name or snapshot['task_states'].get(task_name) != 'Q'
                    or (control.get('await') or {}).get('operation_id') != operation_id
                    or not binding.get('binding_id') or not binding.get('session_id')):
                raise ValueError('Abort requires the current Task in Q and its exact wait operation ID.')
            decisions = snapshot['decisions']
            waits = ('await_operation', 'external_operation_started', 'external_operation_finished', 'run_abort_wait')
            index = next((i for i in range(len(decisions) - 1, -1, -1)
                          if decisions[i]['kind'] in waits and decisions[i].get('operation_id') == operation_id), None)
            if index is None:
                raise ValueError('No committed record for the active wait.')
            wait = decisions[index]
            child = wait['kind'] == 'await_operation' and wait.get('status') in (
                'launching', 'waiting', 'unknown', 'mismatched')
            provider = wait['kind'] == 'external_operation_started' and wait.get('status') == 'waiting'
            if (not (child or provider) or wait.get('task_name') != task_name
                    or not wait.get('claim_id') or not wait.get('binding_id')):
                raise ValueError('Abort requires a committed, nonterminal wait for this Task.')
            claims = control['claims']
            claim = claims.get(task_name)
            if not (claim and claim.get('claim_id') == wait['claim_id']
                    and claim.get('binding_id') == binding['binding_id'] == wait['binding_id']):
                # Takeover intentionally strips the old child claim and handle.
                # Recover under the new binding without transferring either.
                if (not child or claim or binding['binding_id'] == wait['binding_id']
                        or not any(row['kind'] == 'run_takeover' and row.get('binding_id') == binding['binding_id']
                                   for row in decisions[index + 1:])):
                    raise ValueError('The wait does not match the current Task claim or a taken-over child wait.')
                claim = claims[task_name] = {'claim_id': uuid4().hex, 'binding_id': binding['binding_id']}
            del control['await']
            # Preserve a paused Run's explicit stop receipt, which resume must
            # still be able to verify. It already fenced older continuations.
            if control.get('execution_allowed') is True:
                control['stop_revision'] = expected_revision + 1
            audit = {'kind': 'run_abort_wait', 'source': 'local_cli', 'observed_at': datetime.now(timezone.utc).isoformat(),
                     'task_name': task_name, 'operation_id': operation_id, 'from': 'Q', 'to': 'R',
                     'binding_id': wait['binding_id'], 'claim_id': wait['claim_id'],
                     'resumed_binding_id': claim['binding_id'], 'resumed_claim_id': claim['claim_id'],
                     'status': 'aborted', 'reason': reason, 'remote_outcome': 'unknown'}
            if provider:
                audit['provider'] = wait['provider']
            if wait.get('origin_turn_id'):
                audit['origin_turn_id'] = wait['origin_turn_id']
            result = self.commit(run_id, expected_revision=expected_revision, task_states={task_name: 'R'},
                                 decision=audit, control=control)
            return {'run_id': run_id, 'revision': result['revision'], 'task_name': task_name, 'state': 'R',
                    'operation_id': operation_id, 'status': 'aborted', 'remote_outcome': 'unknown',
                    'execution_allowed': control.get('execution_allowed'), 'session_connection': 'unverified'}

    def unblock(self, run_id, task_name, *, expected_revision):
        """Local operator recovery of an ordinary Checkout, never an approval or Clarify answer."""
        from .session_binding import active_block, ordinary_block, terminal_state

        with self.binding_lock():
            snapshot = self.read(run_id)
            if snapshot['revision'] != expected_revision:
                raise RunConflictError('Run changed; inspect the current Blocked Checkout before unblocking.')
            if terminal_state(snapshot) == 'cancelled':
                raise ValueError('Cannot unblock a cancelled Run.')
            control = snapshot.get('control') or {}
            binding = control.get('binding') or {}
            claim = (control.get('claims') or {}).get(task_name) or {}
            if (snapshot['task_states'].get(task_name) != 'B' or control.get('execution_allowed') is not True
                    or not claim.get('claim_id') or claim.get('binding_id') != binding.get('binding_id')
                    or not (wait := active_block(snapshot, task_name, claim['claim_id'], binding['binding_id']))
                    or not ordinary_block(snapshot, wait)):
                raise ValueError('Unblock requires the current ordinary Blocked Checkout and its original claim.')
            # Reuse the execution fence for old delivery tokens without discarding claim-bound work.
            control['stop_revision'] = expected_revision + 1
            result = self.commit(run_id, expected_revision=expected_revision, task_states={task_name: 'R'},
                                 control=control, decision={'kind': 'run_unblock', 'source': 'local_cli',
                                 'task_name': task_name, 'from': 'B', 'to': 'R', 'claim_id': claim['claim_id'],
                                 'binding_id': binding['binding_id']})
            return {'run_id': run_id, 'revision': result['revision'], 'task_name': task_name, 'state': 'R',
                    'session_connection': 'unverified'}

    def cancel(self, run_id, *, expected_revision, source='local_cli', reason=None):
        """Permanently revoke Run execution, preserving its Task and audit history."""
        from .session_binding import terminal_state

        if type(expected_revision) is not int or expected_revision < 0:
            raise ValueError('expected_revision must be a non-negative integer')
        if not isinstance(source, str) or not source.strip():
            raise ValueError('Cancellation source is required.')
        if reason is not None and (not isinstance(reason, str) or len(reason) > 1000):
            raise ValueError('Cancellation reason must be text of at most 1000 characters.')
        with self.binding_lock():
            snapshot = self.read(run_id)
            state = terminal_state(snapshot)
            changed = state != 'cancelled'
            if changed:
                if snapshot['revision'] != expected_revision:
                    raise RunConflictError('Run changed; inspect its current revision before cancelling.')
                if state is not None:
                    raise ValueError(f'Cannot cancel a {state} Run.')
                cancellation = {'observed_at': datetime.now(timezone.utc).isoformat(), 'source': source}
                if reason and reason.strip():
                    cancellation['reason'] = reason.strip()
                control = snapshot.get('control') or {}
                control.update(binding=None, execution_allowed=False, claims={},
                               stop_revision=expected_revision + 1, cancelled=cancellation)
                snapshot = self.commit(run_id, expected_revision=expected_revision, task_states={},
                                       control=control, decision={'kind': 'run_cancel', **cancellation})
            return {'run_id': run_id, 'revision': snapshot['revision'], 'changed': changed,
                    'control_state': 'cancelled', 'execution_allowed': False}

    def set_execution(self, run_id, *, allowed, expected_revision: int | None = None) -> dict[str, Any]:
        """Apply an explicit local operator decision, without adjudicating any Task."""
        if type(allowed) is not bool:
            raise ValueError('Execution permission must be boolean.')
        from .session_binding import terminal_state

        action = 'resume' if allowed else 'stop'
        for _ in range(8):
            snapshot = cast("dict[str, Any]", self.read(run_id))
            _check_execution_revision(snapshot, expected_revision, terminal_state(snapshot), action)
            control: Any = snapshot.get('control') or {}
            stop_revision = control.get('stop_revision')
            decisions = snapshot['decisions']
            stopped = (type(stop_revision) is int and 0 < stop_revision <= len(decisions)
                       and decisions[stop_revision - 1]['kind'] == 'run_stop'
                       and control.get('execution_allowed') is False
                       and not any(row['kind'] == 'run_resume' for row in decisions[stop_revision:]))
            if allowed and not control.get('binding'):
                raise ValueError('No saved main Session binding to resume.')
            if allowed and not stopped and control.get('execution_allowed') is not True:
                raise ValueError('Run was not explicitly stopped; resume cannot grant new control.')
            if changed := not (control.get('execution_allowed') is True if allowed else stopped):
                control['execution_allowed'] = allowed
                binding: Any = control.get('binding') or {}
                decision: dict[str, Any] = {'kind': f'run_{action}',
                            'source': 'local_cli' if expected_revision is None else 'dashboard',
                            'observed_at': datetime.now(timezone.utc).isoformat(),
                            'execution_allowed': allowed,
                            'binding_id': binding.get('binding_id')}
                if not allowed:
                    control['stop_revision'] = snapshot['revision'] + 1
                    decision['host_interrupt'] = 'unknown'
                else:
                    _apply_provider_resume_fence(snapshot, control, stop_revision)
                try:
                    snapshot = self.commit(run_id, expected_revision=snapshot['revision'],
                                           task_states={}, decision=decision, control=control)
                except RunConflictError:
                    continue
            result: dict[str, Any] = {'run_id': run_id, 'revision': snapshot['revision'],
                                      'execution_allowed': allowed, 'changed': changed}
            if not allowed:
                result['host_interrupt'] = 'unknown'
            else:
                result['session_connection'] = 'unverified'
            return result
        raise RunConflictError(f'Run {run_id} changed repeatedly; {action} was not committed.')

    def commit(self, run_id: str, *, expected_revision: int,
               task_states: Mapping[str, str], decision: dict, control=None, followup=None, summary=None, publication=None) -> dict:
        """Append a decision and optional linked decision with atomic state changes.

        Callers adjudicate against a read revision. On RunConflictError, re-read
        and adjudicate again. This is a storage primitive, not the Checkout engine.
        """
        if type(expected_revision) is not int or expected_revision < 0:
            raise ValueError('expected_revision must be a non-negative integer')
        decisions = [decision] if followup is None else [decision, followup]
        if any(not isinstance(row, dict) or not row for row in decisions):
            raise ValueError('decision must be a non-empty JSON object')
        if summary is not None:
            summary = normalize_summary(summary)
        # Detach input and normalize to the representation that readers will see.
        records = json.loads(json.dumps(decisions, ensure_ascii=False, allow_nan=False))
        path = self._path(run_id)
        # Do not leave a sidecar in a reservation that has not been published.
        if not path.is_file():
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(path))
        with _writer_lock(path.with_name('writer.lock')):
            snapshot = self.read(run_id)
            if snapshot['revision'] != expected_revision:
                raise RunConflictError(f'Run {run_id}: expected revision {expected_revision}, '
                                       f'found {snapshot["revision"]}')
            from .session_binding import terminal_state
            if terminal_state(snapshot) == 'cancelled' and (
                    task_states or control is not None or followup is not None or summary is not None
                    or publication is not None or records[0].get('kind') != 'task_tool_finished'
                    or records[0].get('late_after_stop') is not True):
                raise ValueError('Cannot change a cancelled Run.')
            entering_block = [task for task, state in task_states.items()
                              if state == 'B' and snapshot['task_states'].get(task) != 'B']
            if entering_block:
                from .interaction import validate_block_transition, validate_linked_block
                if len(records) == 2 and records[1].get('kind') == 'interaction_wait':
                    validate_linked_block(snapshot, entering_block, *records)
                else:
                    validate_block_transition(snapshot, entering_block, records[0])
            previous_states = dict(snapshot['task_states'])
            snapshot['task_states'].update(task_states)
            _validate_states(snapshot['definition']['tasks'], snapshot['task_states'])
            snapshot['decisions'].extend(records)
            snapshot['revision'] += len(records)
            if control is not None:
                snapshot['control'] = control
            if summary is not None:
                snapshot['summary'] = summary
            if terminal_state(snapshot):
                # Fail closed: never publish terminal state while run credentials remain usable.
                from .secrets.env_secrets import cleanup_run_secrets
                cleanup_run_secrets(self._profile, run_id)
            # Run writer -> vault writer; audit projections follow authoritative publication.
            with ExitStack() as transaction:
                if publication is not None:
                    transaction.enter_context(publication(records[0]))
                _publish(path, snapshot)
            from .trajectory.trajectory_business import record_revision
            for index, record in enumerate(records, start=1):
                view = (snapshot if index == len(records) else {**snapshot, 'revision': expected_revision + index,
                                                                 'task_states': previous_states})
                record_revision(self._profile, view, record)
            notify_run_published(self._profile, run_id, records)
        return snapshot
