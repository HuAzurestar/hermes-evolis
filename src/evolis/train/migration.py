"""Compare detached train snapshots with independent, normalized offline evidence. Never replay."""

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from .graph import digest
from .store import SQLiteObservation, preview_migration

__all__ = ['MigrationSource', 'preflight_migration', 'reconcile_snapshot']

_Key = Annotated[str, Field(pattern=r'^[a-zA-Z0-9_.:-]{1,128}$')]
_Sha = Annotated[str, Field(pattern=r'^[a-f0-9]{40}$')]
_Digest = Annotated[str, Field(pattern=r'^[a-f0-9]{64}$')]


class _Record(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True, hide_input_in_errors=True)


class _Source(_Record):
    run_id: _Key
    head: _Sha
    tag: _Key


class _Landing(_Record):
    delivery: _Source
    landing_sha: _Sha
    promotion_run_id: _Key | None


class _Intent(_Record):
    operation_id: _Key
    kind: Literal['publish', 'draft', 'ready', 'merge', 'tag', 'revert']
    attempt: Annotated[int, Field(gt=0)]
    base_sha: _Sha
    head_sha: _Sha
    members: Annotated[list[_Source], Field(min_length=1)]


class _Outcome(_Record):
    operation_id: _Key
    intent_digest: _Digest
    status: Literal['confirmed', 'not_written', 'unknown']
    result_sha: _Sha | None


class _Evidence(_Record):
    repository: Literal['HuAzurestar/hermes-evolis']
    target: Literal['develop', 'main']
    manifest_digest: _Digest
    deliveries: list[_Source]
    landings: list[_Landing]
    intents: list[_Intent]
    outcomes: list[_Outcome]


class _Checkpoint(_Record):
    source_id: _Key
    repository: Literal['HuAzurestar/hermes-evolis']
    target: Literal['develop', 'main']
    revision: Annotated[int, Field(gt=0)]
    manifest_digest: _Digest
    journal_revision: Annotated[int, Field(ge=0)]
    operation_count: Annotated[int, Field(ge=0)]
    evidence_digest: _Digest
    journal_complete: bool
    pending_writes: Annotated[int, Field(ge=0)]


@dataclass(frozen=True, init=False)
class MigrationSource:
    """A trusted export checkpoint and an independent, fresh, read-only observation per call.

    The producer must atomically observe queue and journal, advancing journal_revision on
    every mutation. Count distinct operations, including unresolved ones. Never derive the
    current observation from the candidate file or reuse a pinned SQLite read transaction.
    """

    _captured: _Checkpoint
    _read_current: Callable[[], dict]
    _database: Path | None = None

    def __init__(self, captured: dict, read_current: Callable[[], dict]) -> None:
        object.__setattr__(self, '_captured', _checkpoint(captured))
        object.__setattr__(self, '_read_current', read_current)

    @classmethod
    def from_sqlite(cls, captured: dict, reader: SQLiteObservation) -> 'MigrationSource':
        """Pin an independently supplied export, not the first observation of a possibly stale DB."""
        expected = _checkpoint(captured)

        def observe() -> dict:
            metadata, evidence = reader.read(expected.target)
            return dict(metadata, evidence_digest=_evidence_digest(_Evidence.model_validate(evidence)))

        source = cls(expected.model_dump(), observe)
        object.__setattr__(source, '_database', reader.path)
        return source

    def verify(self, snapshot: Path | None = None) -> _Checkpoint:
        if self._database is not None and snapshot is not None and self._database.samefile(snapshot):
            raise ValueError('independent_source_required')
        if _checkpoint(self._read_current()) != self._captured:
            raise ValueError('migration_source_changed')
        return self._captured


def _evidence_digest(bundle):
    # Outer collections are sets. The member sequence inside an intent is ordered.
    rows = bundle.model_dump()
    for name in ('deliveries', 'landings', 'intents', 'outcomes'):
        rows[name] = sorted({digest(value) for value in rows[name]})
    return digest(rows)


def _groups(records, key):
    # Never let a last row overwrite conflicting evidence. Ignore byte-equivalent re-deliveries.
    groups = defaultdict(dict)
    for row in records:
        groups[key(row)][digest(row.model_dump())] = row
    return groups


def _history(evidence, reasons):
    deliveries = _groups(evidence.deliveries, lambda row: row.run_id)
    landings = _groups(evidence.landings, lambda row: row.delivery.run_id)
    exact = {}
    for key, rows in deliveries.items():
        if len(rows) != 1:
            reasons.add('conflicting_delivery')
            continue
        exact[key] = next(iter(rows.values()))
    consumed = {}
    for key, rows in landings.items():
        if len(rows) != 1:
            reasons.add('conflicting_landing')
            continue
        proof = next(iter(rows.values()))
        if key not in exact or proof.delivery != exact[key]:
            reasons.add('unmatched_landing')
            continue
        consumed[key] = proof
    by_pin = defaultdict(set)
    for proof in consumed.values():
        by_pin[proof.delivery.head, proof.delivery.tag].add((proof.landing_sha, proof.promotion_run_id))
    if any(len(matches) > 1 for matches in by_pin.values()):
        reasons.add('conflicting_consumption')
    return exact, consumed


def _pin_matches(pin, delivery):
    return delivery is not None and pin == {'head': delivery.head, 'tag': delivery.tag}


def _archive_matches(entry, proof):
    return proof is not None and entry['observed_landing'] == {
        'landing_sha': proof.landing_sha, 'promotion_run_id': proof.promotion_run_id,
    }


def _entry_reasons(entry, delivery, proof, seen):
    reasons = set()
    pin = entry['deferred_pin'] or entry['observed_pin']
    if pin and not _pin_matches(pin, delivery):
        reasons.add('delivery_mismatch' if delivery else 'missing_delivery')
    if not pin and delivery:
        reasons.add('unbound_delivery')
    if entry['status'] == 'landed':
        if not _archive_matches(entry, proof):
            reasons.add('landing_mismatch' if proof else 'missing_landing')
    elif entry['observed_landing']:
        reasons.add('unexpected_landing')
    if entry['disposition'] != 'archive' and (proof or (pin and (pin['head'], pin['tag']) in seen)):
        reasons.add('consumed_source')
    return reasons


def _check_history(view, evidence, deliveries, consumed, reasons):
    # Even disputed historical pins quarantine aliases. They never count as matched landings.
    seen = {(row.delivery.head, row.delivery.tag) for row in evidence.landings}
    tagged = defaultdict(set)
    for delivery in evidence.deliveries:
        tagged[delivery.tag].add(delivery.head)
    if any(len(heads) > 1 for heads in tagged.values()):
        reasons.add('conflicting_tag')
    queued = {entry['legacy_run_id'] for entry in view['entries']}
    if deliveries.keys() - queued - consumed.keys():
        reasons.add('unaccounted_delivery')
    diagnostics = []
    for entry in view['entries']:
        key = entry['legacy_run_id']
        issues = _entry_reasons(entry, deliveries.get(key), consumed.get(key), seen)
        reasons.update(issues)
        if issues:
            diagnostics.append({'node_id': entry['node_id'], 'reasons': sorted(issues)})
    return diagnostics


def _outcome_reason(intent, result, consumed, manifest):
    if result.intent_digest != digest([manifest, intent.model_dump()]):
        return 'write_identity_mismatch'
    if result.status == 'unknown':
        return 'write_unresolved'
    if result.status == 'not_written':
        landed = intent.kind == 'merge' and any(member.run_id in consumed for member in intent.members)
        return 'write_conflict' if result.result_sha or landed else 'not_written_review'
    return _confirmed_reason(intent, result.result_sha, consumed)


def _confirmed_reason(intent, result_sha, consumed):
    if not result_sha:
        return 'missing_write_result'
    if intent.kind == 'merge':
        proofs = [consumed.get(member.run_id) for member in intent.members]
        if any(not proof or proof.landing_sha != result_sha for proof in proofs):
            return 'merge_unreconciled'
        owners = {proof.promotion_run_id for proof in proofs if proof}
        if len(owners) != 1 or (len(proofs) > 1 and None in owners):
            return 'ambiguous_merge_owner'
    elif intent.head_sha != result_sha:
        return 'write_result_mismatch'
    return None


def _check_write(intent, rows, deliveries, consumed, manifest):
    unique = {(member.head, member.tag) for member in intent.members}
    if len(unique) != len(intent.members) or len({m.run_id for m in intent.members}) != len(intent.members):
        return 'duplicate_member'
    if any(deliveries.get(member.run_id) != member for member in intent.members):
        return 'write_source_mismatch'
    if len(rows) != 1:
        return 'conflicting_outcome' if rows else 'missing_outcome'
    return _outcome_reason(intent, next(iter(rows.values())), consumed, manifest)


def _writes(evidence, deliveries, consumed, reasons):
    intents = _groups(evidence.intents, lambda row: row.operation_id)
    outcomes = _groups(evidence.outcomes, lambda row: row.operation_id)
    owners = defaultdict(set)
    for intent in evidence.intents:
        for member in intent.members:
            owners[intent.kind, member.head, member.tag].add(intent.operation_id)
    overlaps = {key for keys in owners.values() if len(keys) > 1 for key in keys}
    diagnostics = []
    for key in sorted(intents.keys() | outcomes.keys()):
        rows = intents.get(key, {})
        if len(rows) != 1:
            issue = 'conflicting_intent' if rows else 'orphan_outcome'
        else:
            intent = next(iter(rows.values()))
            issue = _check_write(intent, outcomes.get(key, {}), deliveries, consumed, evidence.manifest_digest)
        if key in overlaps:
            reasons.add('overlapping_write')
            issue = issue or 'overlapping_write'
        if issue:
            reasons.add(issue)
        diagnostics.append({'operation_id': key, 'reason': issue, 'replay_allowed': False})
    return diagnostics


def reconcile_snapshot(snapshot: Path, *, snapshot_sha256: str, target: str, evidence: dict) -> dict:
    """Recreate the preview, not a caller-edited projection. Receipts never remove inventory fences."""
    bundle = _Evidence.model_validate(evidence)
    view = preview_migration(snapshot, snapshot_sha256=snapshot_sha256, target=target)
    return _reconcile(view, bundle, target)


def _reconcile(view, bundle, target, *, source_digest=None):
    if bundle.target != target or bundle.manifest_digest != view['manifest_digest']:
        raise ValueError('evidence_scope_changed')
    reasons = set(view['blockers'])
    deliveries, consumed = _history(bundle, reasons)
    nodes = _check_history(view, bundle, deliveries, consumed, reasons)
    writes = _writes(bundle, deliveries, consumed, reasons)
    report = {'manifest_digest': bundle.manifest_digest, 'target': target,
              'evidence_digest': _evidence_digest(bundle),
              'matched_history': sorted(digest(row.model_dump()) for row in consumed.values()),
              'node_issues': nodes, 'writes': writes, 'blockers': sorted(reasons),
              'cutover_allowed': False, 'replay_allowed': False}
    if source_digest is not None:
        report['source_digest'] = source_digest
    return {**report, 'report_digest': digest(report)}


def _checkpoint(raw: dict) -> _Checkpoint:
    if not isinstance(raw, dict):
        raise ValueError('missing_source_checkpoint')
    checkpoint = _Checkpoint.model_validate(raw)
    if not checkpoint.journal_complete or checkpoint.journal_revision < checkpoint.operation_count:
        raise ValueError('incomplete_journal')
    if checkpoint.pending_writes:
        raise ValueError('pending_write')
    return checkpoint


def preflight_migration(snapshot: Path, *, snapshot_sha256: str, target: str, evidence: dict,
                        source: MigrationSource) -> dict:
    """Check an independent inventory before and after reconciliation. Never reserve or cut over.

    The checkpoint covers the normalized evidence set, not merely the IDs supplied by a caller.
    Even a clean result must be revalidated under the future writer's exclusive fence.
    """
    if not isinstance(source, MigrationSource):
        raise ValueError('migration_source_required')
    expected = source.verify(snapshot)
    bundle = _Evidence.model_validate(evidence)
    view = preview_migration(snapshot, snapshot_sha256=snapshot_sha256, target=target)
    if (expected.target != target or expected.revision != view['revision']
            or expected.manifest_digest != view['manifest_digest']):
        raise ValueError('source_inventory_mismatch')
    report = _reconcile(view, bundle, target, source_digest=digest(expected.model_dump()))
    if expected.operation_count != len(report['writes']) or expected.evidence_digest != report['evidence_digest']:
        raise ValueError('journal_coverage_mismatch')
    source.verify(snapshot)
    return report
