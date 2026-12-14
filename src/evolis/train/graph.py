"""Project hard edges separately from delivery batches. No side effects."""

import hashlib
import json
from graphlib import CycleError, TopologicalSorter

from ..workflows.merge_train.queue import RunNode, plan_queue  # noqa: TID252 - relocatable Hermes payload

__all__ = ['HEAT', 'PROMOTE', 'assembly', 'digest', 'project', 'validate']

HEAT = 'evolis-development'
PROMOTE = 'evolis-release-promote'
_MAX_NODES = 500
_MAX_EDGES = 2000


def digest(value: object) -> str:
    data = json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def _source(node, index):
    return [index[key] for key in node['after'] if index[key]['workflow_id'] == HEAT
            and index[key]['issue_id'] == node['issue_id']]


def validate(nodes):
    index = {item['node_id']: item for item in nodes}
    if len(index) != len(nodes) or len(nodes) > _MAX_NODES or sum(len(n['after']) for n in nodes) > _MAX_EDGES:
        raise ValueError('Invalid graph size or duplicate node')
    if len({(n['project_id'], n['issue_id'], n['workflow_id']) for n in nodes}) != len(nodes):
        raise ValueError('Duplicate intent')
    for item in nodes:
        _check_edges(item, index)
    try:
        return tuple(TopologicalSorter({k: n['after'] for k, n in index.items()}).static_order())
    except CycleError as exc:
        raise ValueError('cycle') from exc


def _check_edges(node, index):
    parents = node['after']
    if len(set(parents)) != len(parents) or set(parents) - index.keys():
        raise ValueError('Duplicate or missing predecessor')
    if any(index[k]['project_id'] != node['project_id'] for k in parents):
        raise ValueError('Cross-project dependency')
    if node['workflow_id'] == PROMOTE and len(_source(node, index)) != 1:
        raise ValueError('Promotion requires its own heat delivery')


def _state(node, source, slot, missing):
    if missing:
        return 'declared', 'waiting_for_landing', None
    if node['workflow_id'] == HEAT:
        if not node['run_id']:
            return 'declared', None, None
        if not source or source.status in {'ejected', 'replaced'}:
            return 'unavailable', 'unavailable', None
        if source.status in {'completed', 'landed'}:
            return 'landed', 'landed', source.pinned_car().fixed_tag
        return 'bound', 'awaiting_pin', None
    return _promotion(source, slot)


def _promotion(source, slot):
    if not source:
        return 'unavailable', 'unavailable', None
    if source.status == 'landed' and not source.external_landing and not source.landing_sha:
        return 'unavailable', 'unavailable', None
    if source.status == 'landed':
        proof = source.external_landing
        return 'landed', 'landed', proof.landing_sha if proof else source.landing_sha
    if slot and source.run_id in slot['source_run_ids']:
        return 'reserved', 'already_bound', None
    return 'ready', None, None


def _source_policy(node, source, sources):
    """Board policy may tighten a delivery pin, never drop legacy constraints."""
    if node['workflow_id'] != PROMOTE or not source:
        return node, False
    effective = {**node, 'no_pack': node['no_pack'] or source.no_pack}
    for key in source.after:
        parent = sources.get(key)
        if not parent or _promotion(parent, None)[0] != 'landed':
            return effective, True
    return effective, False


def _actions(node, reason, referenced):
    if node['run_id'] or reason in {'already_bound', 'landed', 'unavailable'}:
        return []
    result = ['set_deps', 'set_policy']
    if node['node_id'] not in referenced:
        result.append('remove')
    if not reason and node['workflow_id'] == HEAT:
        result.append('bind')
    return result


def project(nodes, sources, slot, *, paused):
    index = {n['node_id']: n for n in nodes}
    referenced = {k for n in nodes for k in n['after']}
    projected = {}
    for key in validate(nodes):
        node = index[key]
        missing = [k for k in node['after'] if projected[k]['lifecycle'] != 'landed']
        heat = node if node['workflow_id'] == HEAT else _source(node, index)[0]
        source_id = heat['run_id']
        source = sources.get(source_id)
        node, held = _source_policy(node, source, sources)
        lifecycle, reason, receipt = _state(node, source, slot, missing)
        if held and lifecycle == 'ready':
            lifecycle, reason = 'unavailable', 'unavailable'
        if paused and not reason:
            reason = 'paused'
        eligibility = {'eligible': reason is None, 'reason': reason, 'blocked_by': missing,
                       'actions': _actions(node, reason, referenced)}
        projected[key] = {**node, 'lifecycle': lifecycle, 'source_run_id': source_id,
                          'landing_receipt': receipt, 'eligibility': eligibility}
        if lifecycle == 'reserved':
            projected[key]['run_id'] = slot['promotion_run_id']
        if lifecycle == 'landed' and node['workflow_id'] == PROMOTE:
            source = sources[source_id]
            proof = source.external_landing
            projected[key]['run_id'] = (proof.promotion_run_id or None) if proof else source.promotion_run_id
    return [projected[key] for key in index]


def _groups(nodes):
    groups = []
    previous = None
    for item in sorted(nodes, key=lambda item: -item['priority']):
        policy = (item['project_id'], item['workflow_id'], item['definition_digest'])
        if previous != policy:
            groups.append([])
        groups[-1].append(item)
        previous = policy
    return groups


def _batches(group, sources, limit):
    index = {n['node_id']: n for n in group}
    cars = {key: sources[item['source_run_id']].pinned_car() for key, item in index.items()}
    queue = [RunNode(key, cars[key], status='completed', no_pack=item['no_pack']) for key, item in index.items()]
    plan = plan_queue(queue, max_pack_size=limit)
    for batch, boundary in zip(plan.batches, plan.boundaries, strict=True):
        members = [{'node_id': key, 'generation': index[key]['generation'], 'no_pack': index[key]['no_pack'],
                    'source_run_id': index[key]['source_run_id'], 'fixed_tag': cars[key].fixed_tag,
                    'head_sha': cars[key].head} for key in batch]
        yield members, boundary.reason if boundary else None


def assembly(nodes, sources, view, slot, limit):
    eligible = [n for n in nodes if n['lifecycle'] == 'ready']
    blocks = ['native_workflow_required']
    if slot:
        blocks.append('slot_busy')
    if view['paused']:
        blocks.append('paused')
    batches = []
    for group in _groups(eligible):
        for members, reason in _batches(group, sources, limit):
            plan = digest([view, group[0]['project_id'], group[0]['definition_digest'], members])
            batches.append({'plan_id': plan, 'cars': members, 'split_reason': reason,
                            'dispatchable': False, 'blocked_by': blocks})
    return batches
