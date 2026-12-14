"""Translate the native promotion receipt into a fenced AwaitEngine target."""

import json
import logging
import sqlite3
from dataclasses import asdict
from hashlib import sha256

from ...connectors.github.release_observer import (  # noqa: TID252 - relocatable Hermes payload
    FIXED_CD,
    READY_CI,
    ReleaseObserver,
)
from ...core.await_engine import AwaitEngine, AwaitSpec, AwaitStore  # noqa: TID252 - relocatable Hermes payload
from ...core.session_binding import ControlDenied  # noqa: TID252 - relocatable Hermes payload
from ...train.pack_await import PackObserver, trigger  # noqa: TID252 - relocatable Hermes payload

__all__ = ['DURABLE', 'trigger', 'PROMOTION_RELEASE', 'PROMOTION_LAND', 'promotion_landing_target', 'release_engine',
           'release_readback', 'release_delivery_id', 'reconcile_outbox']

PROMOTION_RELEASE = 'promotion-release'
PROMOTION_LAND = 'evolis_land_promote'
DURABLE = {PROMOTION_RELEASE: 'land-promote', **{p: task for task, p, _ in trigger.ROUTES.values()}}


def release_engine(root, clock):
    observers = {k: ReleaseObserver(k) for k in (READY_CI, FIXED_CD)}
    return AwaitEngine(AwaitStore.for_profile(root), {**observers, trigger.KIND: PackObserver()},
                       clock=clock, poll_interval=20)


def promotion_landing_target(snapshot, receipt):
    if (receipt.get('status') != 'ok' or receipt.get('late_after_stop') or receipt.get('late_after_takeover')
            or receipt.get('task_name') != 'land-promote' or receipt.get('tool_name') != PROMOTION_LAND):
        return None
    result = receipt.get('result') or {}
    kind = {'awaiting_ready_release_ci': READY_CI, 'fixed_tag_pending': FIXED_CD}.get(result.get('state', ''))
    if kind is None:
        return None
    target = {key: str(result[key]) for key in ('repository', 'pr_number', 'head_sha', 'base_sha', 'base_branch')}
    target['kind'] = kind
    if kind == READY_CI:
        intent = next((d for d in reversed(snapshot['decisions']) if d['kind'] == 'delivery_write_intent'
                       and d.get('tool_name') == PROMOTION_LAND
                       and d.get('write_key') == 'ready:' + target['head_sha']
                       and all(d.get(k) == receipt.get(k) for k in ('task_name', 'binding_id', 'claim_id'))
                       and d.get('stop_revision') == snapshot['control'].get('stop_revision')
                       and all((d.get('ready_scope') or {}).get('candidate', {}).get(k) == result[k]
                               for k in ('repository', 'pr_number', 'head_sha', 'base_sha', 'base_branch'))),
                      None)
        if not intent or type(intent.get('ready_after')) is not int:
            return None
        target.update(ready_after=str(intent['ready_after']), source_id=intent['call_id'])
    else:
        target.update(merge_sha=result['merge_sha'], version=result['version'], source_id=result['merge_sha'])
    if any(d.get('kind') == 'external_operation_finished' and d.get('provider') == PROMOTION_RELEASE
           and d.get('target') == target for d in snapshot['decisions']):
        return None  # A terminal outcome never starts another budget for this exact target.
    return target


def _spec(snapshot, op):
    kind = op['target']['kind']
    scope = {key: str(op[key]) for key in ('claim_id', 'binding_id', 'session_id', 'stop_revision')}
    scope['run_id'] = snapshot['run_id']
    timeout = int(op['target']['timeout_seconds']) if kind == trigger.KIND else 1800
    return AwaitSpec(op['operation_id'], kind, op['target'], timeout=timeout, scope=scope)


def release_readback(engine, snapshot, op):
    spec = _spec(snapshot, op)
    # A scheduler restart should not grant a new startup or operation deadline.
    try:
        state = engine.store.read(spec.await_id)
    except KeyError:
        state = engine.register(spec, started_at=op['started_at'])
    if state.spec != spec or state.started_at != op['started_at']:
        raise ControlDenied('Release Await does not match the original Run and claim.')
    if retired := engine.store.retirement(spec.await_id):
        fence = (snapshot['control'].get('await') or {}).get('provider_resume_fence')
        if retired[0] != 'stopped' or fence is None or fence != snapshot['control'].get('stop_revision'):
            raise ControlDenied('A fenced release result cannot resume this operation.')
    if state.readback is None:
        state = engine.poll(spec.await_id)
    return asdict(state.readback) if state.readback is not None else None


def release_delivery_id(op):
    if op.get('provider') in (trigger.PROVIDER, trigger.BASE, trigger.SUBSET):
        return trigger.delivery_id(op)
    return sha256(f"release-wake:{op['operation_id']}".encode()).hexdigest()[:32]


def _handoff(journal, state, snapshot, owns):
    key = state.spec.await_id
    rows = [d for d in snapshot['decisions'] if d.get('operation_id') == key]
    op = next((d for d in rows if d['kind'] == 'external_operation_started'), None)
    if not op or op.get('provider') not in DURABLE or op.get('task_name') != DURABLE[op['provider']]:
        return  # Unknown owner: do not claim or acknowledge another consumer's request.
    if _spec(snapshot, op) != state.spec or op['started_at'] != state.started_at:
        journal.retire_wake(key, 'target_or_scope_changed', snapshot['revision'])
        return
    finish = next((d for d in rows if d['kind'] == 'external_operation_finished'), None)
    if finish:
        fields = ('task_name', 'provider', 'claim_id', 'session_id', 'binding_id', 'target', 'started_at')
        if (finish.get('status') == 'finished' and finish.get('delivery_id') == release_delivery_id(op)
                and all(finish.get(k) == op[k] for k in fields)
                and finish.get('result') == json.loads(json.dumps(asdict(state.readback)))):
            journal.acknowledge_wake(key)
        else:
            journal.retire_wake(key, 'conflicting_completion', snapshot['revision'])
    elif not owns(snapshot, op, 'Q'):
        control = snapshot.get('control') or {}
        reason = ('cancelled' if control.get('cancelled') else
                  'aborted' if any(r['kind'] == 'run_abort_wait' for r in rows) else
                  'stopped' if control.get('execution_allowed') is False else 'owner_changed')
        journal.retire_wake(key, reason, snapshot['revision'])


def reconcile_outbox(root, store, owns, journal=None):
    """Lease holder only. Never poll, deliver or mutate the Run during outbox reconciliation."""
    if journal is None and not (root / 'evolis' / 'await_engine' / 'awaits.sqlite3').is_file():
        return None
    try:
        journal = journal or AwaitStore.for_profile(root)
        for state in journal.pending_states():
            if state.spec.kind not in (READY_CI, FIXED_CD, trigger.KIND) or state.readback is None:
                continue
            try:
                snapshot = store.read(state.spec.scope['run_id'])
                _handoff(journal, state, snapshot, owns)
            except (OSError, ValueError, KeyError) as exc:
                logging.getLogger(__name__).warning('Release owner unresolved: %s (%s)',
                                                     state.spec.await_id, type(exc).__name__)
    except sqlite3.Error as exc:
        logging.getLogger(__name__).warning('Release outbox deferred (%s)', type(exc).__name__)
    return journal
