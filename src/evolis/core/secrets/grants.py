"""Internal, metadata-only authorization journal for trusted secret consumers.

Reserved grant events in SQLite's append-only ``audit_events`` table are the
source of truth. Do not write them through the generic audit API, prune them,
or import them into another Profile. No new schema or startup hook is needed.
"""

from collections.abc import Callable, Generator
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from sqlite3 import Connection, connect
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import ConfigDict, StringConstraints, ValidationError, model_validator

from evolis.contracts.config import ProjectKey
from evolis.contracts.rpc import Identifier, RunId, ToolName, WireModel
from evolis.contracts.secrets import (
    GrantBinding,
    GrantRequest,
    SecretError,
    SecretErrorCode,
    SecretGrant,
    SecretName,
    SecretUsed,
)
from evolis.storage.database import Database

from . import env_secrets

__all__ = ['ClaimRef', 'GrantApproval', 'GrantContext', 'GrantDenied', 'GrantStore', 'UseResult', 'outstanding_claims']


class ClaimRef(WireModel):
    model_config = ConfigDict(frozen=True)

    run_id: RunId
    task: Identifier
    claim_id: Identifier


class GrantContext(WireModel):
    """Live context from the trusted caller, never from model arguments."""

    model_config = ConfigDict(frozen=True)

    profile_root: Path
    claim: ClaimRef
    project: ProjectKey | None = None
    binding: GrantBinding
    requires_secrets: frozenset[SecretName]
    allowed_tools: frozenset[ToolName]  # Task allowlist intersected with registered consumers

    @model_validator(mode='after')
    def check_binding(self) -> 'GrantContext':
        if (self.binding.run_id, self.binding.task) != (self.claim.run_id, self.claim.task):
            raise ValueError('Binding does not match claim.')
        if self.binding.scope == 'project' and self.binding.project != self.project:
            raise ValueError('Binding does not match selected project.')
        return self


class GrantApproval(WireModel):
    """Verified initial human approval receipt, constructed only by trusted code.

    The approval boundary must authenticate the decision and supply its stable,
    single-decision ID within this Run. This type does not authenticate a human
    or a receipt.
    """

    model_config = ConfigDict(frozen=True)

    approval_id: Identifier
    profile_root: Path
    claim: ClaimRef
    project: ProjectKey | None = None
    request: GrantRequest


class GrantDenied(Exception):
    """Stable authorization failure; never contains input or diagnostics."""

    def __init__(self, code: SecretErrorCode):
        self.error = SecretError(code=code)
        super().__init__(code)


class UseResult(WireModel):
    """A5 outcome for a committed use, not an authorization denial.

    Only the trusted vault boundary may supply its existing 16-hex master-key
    fingerprint. Never pass a fingerprint of a secret value. This outcome is
    held separately from the public SecretUsed receipt.
    """

    model_config = ConfigDict(frozen=True)

    outcome: Literal['succeeded', 'failed', 'secret_unavailable']
    key_fingerprint: Annotated[str, StringConstraints(pattern=r'^[0-9a-f]{16}$')] | None = None

    @model_validator(mode='after')
    def check_fingerprint(self) -> 'UseResult':
        if self.outcome == 'succeeded' and self.key_fingerprint is None:
            raise ValueError('Successful use requires a master-key fingerprint.')
        return self


class _Issued(WireModel):
    grant: SecretGrant
    claim: ClaimRef
    project: ProjectKey | None
    approval_id: Identifier


class _Revoked(WireModel):
    grant_id: Identifier


class _RunRef(WireModel):
    run_id: RunId


class _Result(WireModel):
    grant_id: Identifier
    use_number: int
    result: UseResult


class _Journal:
    """Replay one Run's reserved event types under the Profile DB writer lock."""

    def __init__(self, conn: Connection, run_id: str):
        self.closed = False
        self.closed_claims: set[tuple[str, str]] = set()
        self.revoked: set[str] = set()
        self.grants: dict[str, _Issued] = {}
        self.approvals: set[str] = set()
        self.uses: dict[str, list[SecretUsed]] = {}
        self.results: dict[tuple[str, int], UseResult] = {}
        rows = conn.execute(
            """SELECT event_type, details_json FROM audit_events WHERE run_id = ? AND event_type IN
               ('grant.issued', 'grant.revoked', 'grant.claim_revoked', 'grant.run_revoked',
                'secret_used', 'grant.use_result') ORDER BY event_id""", (run_id,),
        )
        for kind, details in rows:
            self._apply(kind, details)

    def _apply(self, kind: str, details: str) -> None:
        if kind == 'grant.issued':
            issue = _Issued.model_validate_json(details)
            self.grants[issue.grant.grant_id] = issue
            self.approvals.add(issue.approval_id)
        elif kind == 'grant.revoked':
            self.revoked.add(_Revoked.model_validate_json(details).grant_id)
        elif kind == 'grant.claim_revoked':
            claim = ClaimRef.model_validate_json(details)
            self.closed_claims.add((claim.task, claim.claim_id))
        elif kind == 'grant.run_revoked':
            self.closed = True
        elif kind == 'secret_used':
            use = SecretUsed.model_validate_json(details)
            self.uses.setdefault(use.grant_id, []).append(use)
        elif kind == 'grant.use_result':
            row = _Result.model_validate_json(details)
            self.results[row.grant_id, row.use_number] = row.result

    def claim_closed(self, claim: ClaimRef) -> bool:
        return self.closed or (claim.task, claim.claim_id) in self.closed_claims

    def outstanding(self, now: datetime) -> Generator[ClaimRef, None, None]:
        for grant_id, issued in self.grants.items():
            request = issued.grant.request
            if (not self.claim_closed(issued.claim) and grant_id not in self.revoked and request.expires_at > now
                    and len(self.uses.get(grant_id, ())) < request.max_uses):
                yield issued.claim


def _now() -> datetime:
    return datetime.now(timezone.utc)


def outstanding_claims(profile: Path) -> tuple[ClaimRef, ...]:
    """Read claims for unexpired, unspent and unfenced grants; do not open a writer or migrate."""
    path = profile / 'evolis' / 'storage.sqlite3'
    if path.resolve() != path or any(path.with_name(path.name + suffix).is_symlink() for suffix in ('-wal', '-shm')):
        raise ValueError('Unsafe Grant database location.')
    if not path.exists():
        return ()
    if not path.is_file():
        raise ValueError('Invalid Grant database location.')
    with closing(connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.2)) as conn:
        conn.execute('BEGIN')  # Keep the list of Runs and their journal rows on one SQLite snapshot.
        runs = conn.execute("SELECT DISTINCT run_id FROM audit_events WHERE event_type = 'grant.issued'")
        now = _now()
        return tuple(claim for (run_id,) in runs for claim in _Journal(conn, run_id).outstanding(now))


def _binding_fields(binding: GrantBinding) -> tuple[str, str | None, str, str, str, str]:
    return (binding.scope, binding.project, binding.run_id, binding.task, binding.tool, binding.secret)


def _audit(conn: Connection, event: str, actor: str, run_id: str, row: WireModel | None = None) -> None:
    conn.execute(
        'INSERT INTO audit_events (event_type, actor, run_id, details_json) VALUES (?, ?, ?, ?)',
        (event, actor, run_id, '{}' if row is None else row.model_dump_json()),
    )


class GrantStore:
    """Profile-owned Grant lifecycle, not a vault, approval surface or tool.

    The caller must hold the live Run/claim authority across validation and
    consumption and serialize claim changes with it. The DB lock linearizes
    this journal's checks and writes, not the external Run state or tool IO.
    """

    def __init__(self, profile_root: Path, *, clock: Callable[[], datetime] = _now):
        self._root = profile_root.resolve(strict=True)
        path = self._root / 'evolis' / 'storage.sqlite3'
        self._db = Database(path)
        if self._db.path != path:
            raise ValueError('Unsafe Grant database location.')
        self._clock = clock

    @contextmanager
    def _write(self) -> Generator[Connection, None, None]:
        with self._db.connect() as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                yield conn
            except ValidationError:
                # Do not surface raw journal or model validation errors.
                raise ValueError('Invalid Grant metadata.') from None

    def _time(self) -> datetime:
        now = self._clock()
        if now.utcoffset() is None:
            raise ValueError('Grant clock must use aware timestamps.')
        return now.astimezone(timezone.utc)

    def _context(self, context: GrantContext) -> GrantContext:
        ctx = GrantContext.model_validate(context)
        if ctx.profile_root.resolve() != self._root:
            raise GrantDenied('scope_mismatch')
        return ctx

    @staticmethod
    def _policy(ctx: GrantContext) -> None:
        if ctx.binding.secret not in ctx.requires_secrets:
            raise GrantDenied('not_declared')
        if ctx.binding.tool not in ctx.allowed_tools:
            raise GrantDenied('tool_not_allowed')

    def issue(
        self, request: GrantRequest, context: GrantContext, *, approval: GrantApproval | None = None,
    ) -> SecretGrant:
        """Issue once for an exact verified approval, or raise GrantDenied."""
        ctx = self._context(context)
        request = GrantRequest.model_validate(request)
        if _binding_fields(request) != _binding_fields(ctx.binding):
            raise GrantDenied('scope_mismatch')
        self._policy(ctx)
        if approval is None:
            raise GrantDenied('approval_required')
        approval = GrantApproval.model_validate(approval)
        if ((approval.profile_root.resolve(), approval.claim, approval.project, approval.request)
                != (self._root, ctx.claim, ctx.project, request)):
            raise GrantDenied('approval_required')

        with self._write() as conn:
            journal = _Journal(conn, ctx.claim.run_id)
            if journal.claim_closed(ctx.claim):
                raise GrantDenied('revoked')
            if request.expires_at <= self._time():
                raise GrantDenied('expired')
            if approval.approval_id in journal.approvals:
                raise GrantDenied('approval_required')
            grant = SecretGrant(grant_id=uuid4().hex, request=request)
            row = _Issued(grant=grant, claim=ctx.claim, project=ctx.project, approval_id=approval.approval_id)
            _audit(conn, 'grant.issued', 'grant-authorizer', ctx.claim.run_id, row)
            return grant

    def consume(self, grant_id: str, context: GrantContext) -> SecretUsed:
        """Spend one use before resolving material, even if later tool IO fails."""
        ctx = self._context(context)
        self._policy(ctx)
        with self._write() as conn:
            journal = _Journal(conn, ctx.claim.run_id)
            issued = journal.grants.get(grant_id)
            if issued is None:
                raise GrantDenied('grant_not_found')
            now = self._time()
            count = self._check_use(journal, issued, ctx, now)
            use = SecretUsed(event='secret_used', grant_id=grant_id, scope=ctx.binding.scope,
                             run_id=ctx.claim.run_id, task=ctx.claim.task, tool=ctx.binding.tool,
                             secret=ctx.binding.secret, used_at=now, use_number=count + 1)
            _audit(conn, 'secret_used', 'grant-consumer', ctx.claim.run_id, use)
            return use

    @staticmethod
    def _check_use(journal: _Journal, issued: _Issued, ctx: GrantContext, now: datetime) -> int:
        grant = issued.grant
        if (issued.claim != ctx.claim or issued.project != ctx.project
                or _binding_fields(grant.request) != _binding_fields(ctx.binding)):
            raise GrantDenied('scope_mismatch')
        if journal.claim_closed(ctx.claim) or grant.grant_id in journal.revoked:
            raise GrantDenied('revoked')
        if grant.request.expires_at <= now:
            raise GrantDenied('expired')
        count = len(journal.uses.get(grant.grant_id, ()))
        if count >= grant.request.max_uses:
            raise GrantDenied('uses_exhausted')
        return count

    def inject(self, grant_id: str, context: GrantContext, consumer: Callable[[dict[str, str]], bool]) -> UseResult:
        """Spend before vault access and call the registered synchronous consumer once.

        Hold live claim authority throughout. The trusted caller selects the consumer
        for binding.tool, never from tool arguments. Pass only the exact bound env
        name to a clean child; do not retain the mapping or publish child output.
        A failure (including an audit write failure) never authorizes replay.
        """
        ctx = self._context(context)
        use = self.consume(grant_id, ctx)
        subject = use.run_id if use.scope == 'run' else ctx.binding.project
        try:
            ok, fingerprint = env_secrets.deliver_scoped_secret(
                self._root, scope=use.scope, subject=subject, name=use.secret, consumer=consumer,
            )
        except env_secrets.SecretError:
            result = UseResult(outcome='secret_unavailable')
        else:
            result = UseResult(outcome='succeeded' if ok else 'failed', key_fingerprint=fingerprint)
        self.record_result(use, result)
        return result

    def record_result(self, use: SecretUsed, result: UseResult) -> bool:
        """Append A5 metadata after trusted tool IO; first result is immutable.

        Exact retries return False. A conflicting retry or unrecorded use fails.
        A crash can leave a spent use without a result; never refund or retry IO
        on that basis. No caller-supplied details, output or material is accepted.
        """
        use = SecretUsed.model_validate(use)
        result = UseResult.model_validate(result)
        with self._write() as conn:
            journal = _Journal(conn, use.run_id)
            uses = journal.uses.get(use.grant_id, ())
            if use.use_number > len(uses) or uses[use.use_number - 1] != use:
                raise GrantDenied('grant_not_found')
            key = use.grant_id, use.use_number
            previous = journal.results.get(key)
            if previous is not None:
                if previous != result:
                    raise ValueError('Grant use result is already recorded.')
                return False
            _audit(conn, 'grant.use_result', 'grant-consumer', use.run_id,
                   _Result(grant_id=use.grant_id, use_number=use.use_number, result=result))
            return True

    def revoke(self, run_id: str, grant_id: str) -> bool:
        """Revoke an individual grant; return whether this appended an event."""
        run_id, grant_id = _RunRef(run_id=run_id).run_id, _Revoked(grant_id=grant_id).grant_id
        with self._write() as conn:
            journal = _Journal(conn, run_id)
            issued = journal.grants.get(grant_id)
            if issued is None or journal.claim_closed(issued.claim) or grant_id in journal.revoked:
                return False
            _audit(conn, 'grant.revoked', 'grant-lifecycle', run_id, _Revoked(grant_id=grant_id))
            return True

    def revoke_claim(self, claim: ClaimRef) -> bool:
        """Fence a completed or revised claim, including late issuance."""
        claim = ClaimRef.model_validate(claim)
        with self._write() as conn:
            if _Journal(conn, claim.run_id).claim_closed(claim):
                return False
            _audit(conn, 'grant.claim_revoked', 'grant-lifecycle', claim.run_id, claim)
            return True

    def revoke_run(self, run_id: str) -> bool:
        """Fence all grants and future issuance for a terminal Run."""
        run_id = _RunRef(run_id=run_id).run_id
        with self._write() as conn:
            if _Journal(conn, run_id).closed:
                return False
            _audit(conn, 'grant.run_revoked', 'grant-lifecycle', run_id)
            return True
