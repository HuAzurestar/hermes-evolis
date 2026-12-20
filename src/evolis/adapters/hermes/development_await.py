"""Development Ready CI: import the committed Q operation; hand off only to its Run."""

import json
import logging
import sqlite3
from dataclasses import asdict
from hashlib import sha256

from ...connectors.github.ci_observer import read_gh_bytes  # noqa: TID252 - relocatable Hermes payload
from ...connectors.github.release_observer import READY_CI, ReleaseObserver  # noqa: TID252 - relocatable Hermes payload
from ...core.await_engine import (  # noqa: TID252 - relocatable Hermes payload
    AwaitEngine,
    AwaitReadback,
    AwaitSpec,
    AwaitStore,
    Observation,
)
from ...core.session_binding import ControlDenied  # noqa: TID252 - relocatable Hermes payload
from ...workflows.development.landing_ci import (  # noqa: TID252 - relocatable Hermes payload
    LAND,
    PROVIDER,
    READY_TIMEOUT,
    matches_ready,
    target,
)

__all__ = ['LAND', 'PROVIDER', 'target', 'DevelopmentObserver', 'reconcile', 'drain']


class DevelopmentObserver:
    """Use the connector's exact Ready selector. No promotion routing or CD reads."""

    def __init__(self, clock, deadline):
        self.clock = clock
        self.deadline = deadline

    def observe(self, target, *, budget):
        if target.get('kind') != PROVIDER:
            raise ValueError('Not a development Ready operation.')
        result = ReleaseObserver(READY_CI, read_gh_bytes).observe(target, budget=budget)
        if self.clock() >= self.deadline:
            return Observation('mid_failed', 'await_timeout', 'Ready observation exceeded the original deadline.')
        return result


def _spec(run, op):
    scope = {k: str(op[k]) for k in ('claim_id', 'binding_id', 'session_id', 'stop_revision')}
    return AwaitSpec(op['operation_id'], PROVIDER, op['target'], timeout=READY_TIMEOUT,
                     scope=dict(scope, run_id=run['run_id']))


def _delivery(key):
    return sha256(f'development-ready:{key}'.encode()).hexdigest()[:32]


def _poll(host, run, op):
    spec = _spec(run, op)
    journal = AwaitStore.for_profile(host.binding.profile_root)
    if op.get('stop_revision') != run['control'].get('stop_revision'):
        # Only reached after an explicit operator resume. Never adopt a pre-stop green receipt.
        journal.retire_wake(spec.await_id, 'stopped', run['revision'])
        return journal, AwaitReadback('failed', 'stopped', 'Original Ready operation stopped.', None,
                                     'Reconcile the previous approval. No further write.')
    # A journal may not exist yet after restart. Verify the admission against
    # the Run before importing it or handing off an already completed wake.
    if not matches_ready(run, op):
        raise ControlDenied('Development CI no longer matches its Ready intent or approval.')
    observer = DevelopmentObserver(host.clock, op['started_at'] + spec.timeout)
    engine = AwaitEngine(journal, {PROVIDER: observer}, clock=host.clock, poll_interval=20)
    try:
        state = journal.read(spec.await_id)
    except KeyError:
        state = engine.register(spec, started_at=op['started_at'])
    if state.spec != spec or state.started_at != op['started_at'] or journal.retirement(spec.await_id):
        raise ControlDenied('Development CI operation was retired or changed.')
    return journal, state.readback or engine.poll(spec.await_id).readback


def reconcile(host, run, op, disconnected):
    """The engine never injects. Persist completion, same claim and wake ID before ACK."""
    try:
        journal, result = _poll(host, run, op)
        if disconnected or not result or host.stopped.is_set() or not host.available():
            return
        key = op['operation_id']
        finish = dict(op, kind='external_operation_finished', status='finished', result=asdict(result),
                      delivery_id=_delivery(key), stop_revision=run['control'].get('stop_revision'))
        control = dict(run['control'])
        del control['await']
        host.store.commit(run['run_id'], expected_revision=run['revision'], task_states={'landing': 'R'},
                          decision=finish, control=control)
        journal.acknowledge_wake(key)
    except sqlite3.Error as exc:
        logging.getLogger(__name__).warning('Development CI journal deferred: %s', type(exc).__name__)


def _handoff(journal, state, run, owns):
    key = state.spec.await_id
    rows = [r for r in run['decisions'] if r.get('operation_id') == key]
    op = next((r for r in rows if r['kind'] == 'external_operation_started'), None)
    if not op or op.get('provider') != PROVIDER or op.get('task_name') != 'landing':
        return
    if _spec(run, op) != state.spec or op['started_at'] != state.started_at:
        journal.retire_wake(key, 'target_or_scope_changed', run['revision'])
        return
    finish = next((r for r in rows if r['kind'] == 'external_operation_finished'), None)
    if finish:
        fields = ('task_name', 'provider', 'claim_id', 'session_id', 'binding_id', 'target', 'started_at',
                  'stop_revision')
        if (finish.get('status') == 'finished' and finish.get('delivery_id') == _delivery(key)
                and all(finish.get(k) == op.get(k) for k in fields)
                and finish.get('result') == json.loads(json.dumps(asdict(state.readback)))):
            journal.acknowledge_wake(key)
        else:
            journal.retire_wake(key, 'conflicting_completion', run['revision'])
    elif not owns(run, op, 'Q'):
        control = run['control']
        if control.get('cancelled'):
            reason = 'cancelled'
        elif any(row['kind'] == 'run_abort_wait' for row in rows):
            reason = 'aborted'
        elif control.get('execution_allowed') is False:
            reason = 'stopped'
        else:
            reason = 'owner_changed'
        journal.retire_wake(key, reason, run['revision'])


def drain(journal, store, owns):
    if journal is None:
        return
    try:
        for state in journal.pending_states():
            if state.spec.kind == PROVIDER and state.readback:
                try:
                    _handoff(journal, state, store.read(state.spec.scope['run_id']), owns)
                except (OSError, ValueError, KeyError) as exc:
                    logging.getLogger(__name__).warning('Development CI owner deferred: %s', type(exc).__name__)
    except sqlite3.Error as exc:
        logging.getLogger(__name__).warning('Development CI outbox deferred: %s', type(exc).__name__)
