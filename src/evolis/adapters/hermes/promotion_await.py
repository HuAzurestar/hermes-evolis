"""Translate the native promotion receipt into a fenced AwaitEngine target."""

from dataclasses import asdict

from ...connectors.github.release_observer import (  # noqa: TID252 - relocatable Hermes payload
    FIXED_CD,
    READY_CI,
    ReleaseObserver,
)
from ...core.await_engine import AwaitEngine, AwaitSpec, AwaitStore  # noqa: TID252 - relocatable Hermes payload
from ...core.session_binding import ControlDenied  # noqa: TID252 - relocatable Hermes payload

__all__ = ['PROMOTION_RELEASE', 'PROMOTION_LAND', 'promotion_landing_target', 'release_engine', 'release_readback']

PROMOTION_RELEASE = 'promotion-release'
PROMOTION_LAND = 'evolis_land_promote'


def release_engine(root, clock):
    return AwaitEngine(AwaitStore.for_profile(root), {k: ReleaseObserver(k) for k in (READY_CI, FIXED_CD)},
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


def release_readback(engine, snapshot, op):
    kind = op['target']['kind']
    scope = {key: str(op[key]) for key in ('claim_id', 'binding_id', 'session_id', 'stop_revision')}
    scope['run_id'] = snapshot['run_id']
    spec = AwaitSpec(op['operation_id'], kind, op['target'], timeout=1800, scope=scope)
    # A scheduler restart should not grant a new startup or operation deadline.
    try:
        state = engine.store.read(spec.await_id)
    except KeyError:
        state = engine.register(spec, started_at=op['started_at'])
    if state.spec != spec:
        raise ControlDenied('Release Await does not match the original Run and claim.')
    if state.readback is None:
        state = engine.poll(spec.await_id)
    return asdict(state.readback) if state.readback is not None else None
