"""Read-only inputs and transition rules for a disposable writer rehearsal, not a cutover API."""

import json
from dataclasses import dataclass
from pathlib import Path

from .graph import digest
from .migration import MigrationSource, preflight_migration
from .store import preview_migration

__all__ = ['Rehearsal', 'prepare_rehearsal']


@dataclass(frozen=True)
class Rehearsal:
    target: str
    snapshot_sha256: str
    revision: int
    report_digest: str
    archive: tuple[str, ...]
    history: tuple[str, ...]

    @property
    def inventory_digest(self) -> str:
        return digest([self.archive, self.history])

    def identity(self, *, owner: str, generation: int) -> str:
        if not owner or not owner.strip() or type(generation) is not int or generation < 1:
            raise ValueError('invalid_rehearsal_owner')
        return digest(['rehearsal/v1', self.target, self.snapshot_sha256, self.revision,
                       self.report_digest, self.inventory_digest, owner, generation])

    def check_return(self, *, inventory_digest: str, revision: int, new_facts: int, unresolved: int) -> None:
        if self.inventory_digest != inventory_digest or self.revision != revision:
            raise ValueError('inventory_changed')
        if type(new_facts) is not int or type(unresolved) is not int or new_facts != 0 or unresolved != 0:
            raise ValueError('forward_repair_required')


def prepare_rehearsal(snapshot: Path, *, snapshot_sha256: str, target: str, evidence: dict,
                      source: MigrationSource) -> Rehearsal:
    """Read a detached backup again. Never accept pre-cleared blockers or replay old approvals."""
    view = preview_migration(snapshot, snapshot_sha256=snapshot_sha256, target=target)
    report = preflight_migration(snapshot, snapshot_sha256=snapshot_sha256, target=target,
                                 evidence=evidence, source=source)
    if report['manifest_digest'] != view['manifest_digest']:
        raise ValueError('inventory_changed')
    if report['blockers']:
        raise ValueError('rehearsal_blocked:' + ','.join(report['blockers']))
    if not view['revision'] or view['archived_count'] != view['queue_count']:
        raise ValueError('archive_only_required')
    archive = tuple(json.dumps(entry, sort_keys=True, separators=(',', ':'), allow_nan=False)
                    for entry in view['entries'])
    return Rehearsal(target, snapshot_sha256, view['revision'], report['report_digest'], archive,
                     tuple(report['matched_history']))
