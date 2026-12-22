"""Host-only ownership of pre-existing Pack refs. No ref creation or implicit grant."""

import math
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..connectors.git.workspace import EVOLIS_REPO, WorkspaceError  # noqa: TID252 - relocatable Hermes payload
from ..connectors.github.pack_dispatch import PackDispatch, staging_branch  # noqa: TID252 - relocatable Hermes payload
from .graph import digest

__all__ = ['PhaseHost', 'StagingHost', 'bind', 'install', 'ownership', 'recheck', 'resolve']

_DENIED = 'pack_dispatch_not_authorized'
_UNKNOWN = 'pack_dispatch_reconcile_required'


@dataclass(frozen=True)
class StagingHost:
    """Trusted reads return complete collections, never an arbitrary first matching record."""

    request: Callable
    owners: Callable
    grants: Callable
    receipts: Callable
    clock: Callable
    principal: Callable


@dataclass(frozen=True)
class PhaseHost:
    """One Profile and one phase. Read-only unless explicitly enabled at host startup.

    Supply a tuple of these via ctx.evolis_pack_hosts. Even an enabled port needs
    an independent live grant. Disable writes on restart without discarding the
    owner and receipt readers; use grant revocation to stop a running sender.
    """

    profile_root: Path
    phase: str
    source: StagingHost
    send: bool = False


_PORTS = {'pack': 'pack_dispatch', 'baseline': 'pack_baseline', 'subset': 'pack_subset'}


def _valid(row, root):
    if type(row) is not PhaseHost or not isinstance(row.profile_root, Path) or row.profile_root != root:
        return False
    if (type(row.phase) is not str or row.phase not in _PORTS
            or type(row.source) is not StagingHost or type(row.send) is not bool):
        return False
    source = row.source
    reads = (source.owners, source.receipts, source.request)
    return all(map(callable, reads + ((source.grants, source.principal, source.clock) if row.send else ())))


def install(wake, rows):
    """Install once before the supervisor starts; an ambiguous bundle enables nothing."""
    wake.pack_scoped = True
    for name in _PORTS.values():
        setattr(wake, name, None)
    if type(rows) is not tuple or not rows:
        return
    root = wake.binding.profile_root
    if (not root.is_absolute() or root.resolve() != root or not all(_valid(row, root) for row in rows)
            or len({row.phase for row in rows}) != len(rows) or len({id(row.source) for row in rows}) != len(rows)):
        return
    for row in rows:
        setattr(wake, _PORTS[row.phase], row)


def resolve(wake, plan, scope, root):
    phase = plan['phase']
    port = getattr(wake, _PORTS[phase], None)
    if isinstance(port, PhaseHost):
        if (not _valid(port, root) or port.phase != phase or wake.binding.profile_root != root
                or not port.send and scope is None):
            raise WorkspaceError(_UNKNOWN if scope is not None else _DENIED)
        return bind(port.source, plan, scope)
    if port is None or getattr(wake, 'pack_scoped', None) is True:
        raise WorkspaceError(_UNKNOWN if scope is not None else _DENIED)
    return bind(port, plan, scope)


def _one(rows, reason):
    if not isinstance(rows, (tuple, list)) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise WorkspaceError(reason)
    return rows[0]


def _id(value):
    return type(value) is int and value > 0


def _time(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def ownership(plan):
    """An expected host record, never an authorization in its own right."""
    key = plan['trigger_id']
    task = 'pack-gate' if plan['phase'] == 'pack' else 'pack-triage'
    if (plan['repository'] != EVOLIS_REPO or plan['provider'] != 'github_actions'
            or plan['event'] != 'workflow_dispatch' or plan['task_name'] != task
            or key != digest({k: v for k, v in plan.items() if k != 'trigger_id'})):
        raise WorkspaceError(_DENIED)
    keys = ('repository', 'trigger_id', 'phase', 'pack_run_id', 'task_name', 'claim_id', 'binding_id',
            'binding_epoch', 'stop_revision', 'operation_id', 'assembly_call_id', 'assembly_digest',
            'selection_digest', 'base_sha', 'head_sha', 'tree_sha', 'provider_workflow', 'workflow_sha256',
            'policy_sha256')
    return dict({k: plan[k] for k in keys}, ref='refs/heads/' + staging_branch(plan))


def _owner(host, plan):
    expected = ownership(plan)
    row = _one(host.owners(expected['ref']), _DENIED)
    if (row.get('immutable') is not True or row.get('bypass_disabled') is not True
            or digest(row.get('scope')) != digest(expected)
            or not all(_id(row.get(k)) for k in ('generation', 'repository_id', 'workflow_id', 'actor_id'))):
        raise WorkspaceError(_DENIED)
    return dict(owner_digest=digest(row), repository_id=row['repository_id'], actor_id=row['actor_id'],
                workflow_id=row['workflow_id'])


def _approval(host, plan, owner):
    row = _one(host.grants(plan['trigger_id']), _DENIED)
    actor = host.principal()
    if not _id(actor) or actor != owner['actor_id']:
        raise WorkspaceError(_DENIED)
    now = host.clock()
    start, end = row.get('valid_from'), row.get('expires_at')
    if (row.get('action') != 'workflow_dispatch' or row.get('approved') is not True
            or row.get('revoked') is not False or row.get('owner_digest') != owner['owner_digest']
            or not isinstance(row.get('approval_id'), str) or not row['approval_id'].strip()
            or not all(_time(t) for t in (start, now, end)) or not start <= now < end):
        raise WorkspaceError(_DENIED)
    return digest(row)


class _Port(PackDispatch):
    """One invocation only. A host can be shared but this binding never is."""

    def __init__(self, host, plan, scope):
        super().__init__(host.request, self.live, self.original)
        self.host = host
        self.owner = _owner(host, plan)
        if scope is None:
            self.approval = _approval(host, plan, self.owner)
        else:
            if (scope.get('branch') != staging_branch(plan) or scope.get('workflow_id') != self.owner['workflow_id']
                    or digest(scope.get('staging')) != digest(self.owner) or not scope.get('grant_digest')):
                raise WorkspaceError(_UNKNOWN)
            self.approval = None  # Reconnection is read-only even if the grant has not expired.

    def live(self, plan, branch):
        return (self.approval is not None and branch == staging_branch(plan)
                and self.owner == _owner(self.host, plan) and self.approval == _approval(self.host, plan, self.owner))

    def verify_remote(self, plan):
        repo = self.request('repos/' + EVOLIS_REPO)
        head = self.get('git/commits/' + plan['head_sha'])
        if (not _id(repo.get('id')) or repo['id'] != self.owner['repository_id']
                or repo.get('full_name') != EVOLIS_REPO or head.get('sha') != plan['head_sha']
                or head['tree']['sha'] != plan['tree_sha']):
            raise WorkspaceError('stale_pack_ref')

    def prepare(self, plan, branch):
        self.verify_remote(plan)
        facts = super().prepare(plan, branch)
        if facts['workflow_id'] != self.owner['workflow_id'] or not self.live(plan, branch):
            raise WorkspaceError(_DENIED)
        return dict(facts, staging=self.owner.copy(), grant_digest=self.approval)

    def dispatch(self, plan, path, body, authorize):
        def fenced(**options):
            authorize(**options)
            if options:
                if not self.live(plan, staging_branch(plan)):
                    raise WorkspaceError(_DENIED)
                authorize(**options)  # Recheck the local stop fence after the host reads.

        self.verify_remote(plan)
        return super().dispatch(plan, path, body, fenced)

    def original(self, plan, scope):
        if self.approval is not None:
            raise WorkspaceError(_UNKNOWN)
        self.verify_remote(plan)
        receipt = _one(self.host.receipts(plan['trigger_id']), _UNKNOWN)
        if (receipt.get('intent_digest') != digest(scope) or receipt.get('action') != 'workflow_dispatch'
                or self.owner != _owner(self.host, plan)):
            raise WorkspaceError(_UNKNOWN)
        return receipt.get('response')


def recheck(port, plan):
    if isinstance(port, _Port) and port.owner != _owner(port.host, plan):
        raise WorkspaceError(_UNKNOWN)


def bind(port, plan, scope):
    if isinstance(port, StagingHost):
        try:
            return _Port(port, plan, scope)
        except (KeyError, TypeError, ValueError, OSError, OverflowError, RuntimeError) as exc:
            raise WorkspaceError(_UNKNOWN if scope is not None else _DENIED) from exc
    if scope is not None and ('staging' in scope or 'grant_digest' in scope):
        raise WorkspaceError(_UNKNOWN)
    return port
