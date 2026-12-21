"""Revalidate a reserved native Pack against the issue-bound promotion and original journal."""

from dataclasses import asdict

from ..connectors.git.workspace import EVOLIS_REPO, WorkspaceError  # noqa: TID252 - relocatable Hermes payload
from ..connectors.multica.multica_intake import BINDING_IDENTITY, binding  # noqa: TID252 - relocatable Hermes payload
from ..core.run_store import RunStore  # noqa: TID252 - relocatable Hermes payload
from ..core.session_binding import terminal_state  # noqa: TID252 - relocatable Hermes payload
from ..core.workflow import read_workflow_definition  # noqa: TID252 - relocatable Hermes payload
from ..storage.train_queue import QueueStorage  # noqa: TID252 - relocatable Hermes payload
from . import intake, pack_await, reservation, single
from .graph import HEAT, PROMOTE, digest

__all__ = ['publish_scope', 'reconcile_publish', 'validate', 'validate_plan', 'single_scope']


def publish_scope(plan):
    train = plan['train']
    pins = {k: plan[k] for k in ('repository', 'base_branch', 'branch', 'base_sha')}
    return dict(native_digest=digest([pins, train]), pack_id=train['pack_id'], head_sha=train['head_sha'],
                tree_sha=train['tree_sha'], owner=train['native']['promotion_run_id'])


def reconcile_publish(snapshot, facts, *, draft=False, remote=None):
    """No foreign Draft adoption or automatic replay on missing provider state."""
    if 'native' not in facts.get('train', {}):
        return
    scope = publish_scope(facts)
    head = scope['head_sha']
    control = snapshot['control']
    task = 'verify-promote'
    expected = dict(task_name=task, claim_id=control['claims'][task]['claim_id'], push_scope=scope,
                    binding_id=control['binding']['binding_id'], stop_revision=control.get('stop_revision'))
    keys = ['push:' + head, 'draft:' + head]
    writes = [row for row in snapshot['decisions'] if row['kind'] == 'delivery_write_intent'
              and row.get('tool_name') == 'evolis_verify_promote' and row.get('write_key') in keys]
    required = keys if draft else keys[:1] if remote else []
    if (snapshot['run_id'] != scope['owner'] or facts['head_sha'] != head or facts['tree_sha'] != scope['tree_sha']
            or remote not in (None, head) or [r['write_key'] for r in writes] != required
            or any(not r.get('call_id') or r.get('late_after_stop') or r.get('late_after_takeover')
                   or any(r.get(k) != v for k, v in expected.items()) for r in writes)):
        raise WorkspaceError('native_publish_reconcile_required')


def _anchor(store, row, owner, key):
    run = store.read(owner)
    scope = run['execution_scope']
    source = binding(store.read(key)) or {}
    issue = scope['issue']
    if (run['definition']['id'] != PROMOTE or digest(run['definition']) != row['workflow_digest']
            or terminal_state(run) or scope.get('review_only') or scope.get('tracker') != 'multica'
            or scope['promotion_source_run'] != key or scope['repository'] != row['repository']
            or key not in [s['run_id'] for s in row['sources']]
            or any(not source.get(k) or source[k] != issue.get(k) for k in BINDING_IDENTITY)):
        raise WorkspaceError('changed_promotion_source')
    return digest({k: issue[k] for k in BINDING_IDENTITY})


def _linked(node, nodes, car, delivery):
    parent, = [nodes[k] for k in node['after'] if nodes[k]['workflow_id'] == HEAT
               and nodes[k]['issue_id'] == node['issue_id']]
    return (parent['run_id'] == car['source_run_id'] and parent['project_id'] == node['project_id']
            and parent['definition_digest'] == delivery['definition_digest'] and not node.get('no_pack'))


def _deliveries(store, view, selection):
    nodes = {n['node_id']: n for n in view['board']['nodes']}
    identities = []
    for car, delivery in zip(selection['cars'], selection['deliveries'], strict=True):
        node = nodes[car['node_id']]
        source = store.read(car['source_run_id'])
        issue = binding(source) or {}
        identities.append(delivery['binding_digest'])
        if (not _linked(node, nodes, car, delivery)
                or node['generation'] != car['generation'] or node['workflow_id'] != PROMOTE
                or node['definition_digest'] != selection['workflow_digest']
                or issue.get('issue_id') != node['issue_id']
                or issue.get('project_id') != node['project_id'] or issue.get('repository') != selection['repository']
                or source['definition']['id'] != HEAT or terminal_state(source) != 'completed'
                or (source.get('execution_scope') or {}).get('review_only')
                or intake.delivery(source, delivery) != delivery):
            raise WorkspaceError('changed_pack_delivery')
    return digest(identities)


def _journal(root, store, row):
    run = store.read(row['pack_run_id'])
    position, = [i for i, r in enumerate(run['decisions']) if r['kind'] == 'external_operation_started']
    proof = pack_await.proof(root, run, run['decisions'][position - 1]['result']['plan'])
    if digest(proof) != digest(row['gate']) or proof['status'] != 'passed':
        raise WorkspaceError('changed_pack_journal')


def validate(root, index, row, owner, anchor):
    try:
        stamp = reservation.check(root, index, row)
        store = RunStore(root)
        issue = _anchor(store, row, owner, anchor)
        storage = QueueStorage(index.database, 'develop')
        selection = (storage.read(identity='train-selection:' + row['operation_id']) or {})['selection']
        if (digest(selection) != row['selection_digest']
                or digest(asdict(read_workflow_definition(root, PROMOTE))) != row['workflow_digest']):
            raise WorkspaceError('changed_pack_selection')
        identities = _deliveries(store, storage.snapshot(require_schema=True), selection)
        _journal(root, store, row)
        return dict(anchor=anchor, issue_digest=issue, pack_checkout=stamp, manifest_digest=row['manifest_digest'],
                    source_bindings_digest=identities, selection_digest=row['selection_digest'],
                    promotion_run_id=owner, queue_revision=row['queue_revision'], trigger_id=row['gate']['trigger_id'],
                    readback_digest=row['gate']['readback_digest'], workflow_digest=row['workflow_digest'])
    except (KeyError, AttributeError, OSError, TypeError, RuntimeError, ValueError, StopIteration) as exc:
        raise WorkspaceError('unverified_native_promotion') from exc


def single_scope(root, row, owner, anchor):
    try:
        proof = single.require(row, single.policy(root))
        identity = dict(row, repository=EVOLIS_REPO, workflow_digest=proof['workflow_digest'])
        issue = _anchor(RunStore(root), identity, owner, anchor)
        return dict(**proof, anchor=anchor, issue_digest=issue, promotion_run_id=owner)
    except (KeyError, OSError, TypeError, ValueError, RuntimeError) as exc:
        raise WorkspaceError('changed_single_promotion') from exc


def validate_plan(root, index, row: dict, owner, plan):
    train = plan['train']
    if 'single' in row or 'single' in train:
        if 'native' in train:
            raise WorkspaceError('Ambiguous promotion proof')
        native = train.get('single') or {}
        expected = single_scope(root, row, owner, native.get('anchor'))
        row = {**row, 'repository': EVOLIS_REPO}
    else:
        native = train.get('native') or {}
        expected = validate(root, index, row, owner, native.get('anchor'))
    pins = [{k: car.get(k) for k in ('run_id', 'head_sha', 'branch', 'tag')} for car in train['sources']]
    first = row['sources'][0]
    if (digest(native) != digest(expected) or pins != row['sources'] or train['ejected'] != row['ejected']
            or plan['source_sha'] != first['head_sha'] or plan['source_tag'] != first['tag']
            or plan['source_branch'] != first['branch'] or plan['alias'] != 'preview'
            or plan['branch'] != 'release-promote-develop-train-' + row['pack_id']
            or train.get('ejection_reasons') != row['ejection_reasons'] or plan['base_branch'] != row['target']
            or any(plan[k] != row[k] for k in ('base_sha', 'version', 'repository'))
            or any(train[k] != row[k] for k in ('head_sha', 'tree_sha', 'pack_id'))):
        raise WorkspaceError('changed_native_promotion')
