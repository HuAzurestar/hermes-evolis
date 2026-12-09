"""SQLite train snapshots and audit entries using the A5 transaction boundary."""

from ...storage.database import Database  # noqa: TID252 - relocatable Hermes payload
from ...storage.state import append_audit, load_run, save_run  # noqa: TID252 - relocatable Hermes payload

__all__ = ['TrainJournal']

_MAX_TRAIN_ID_LENGTH = 128


class TrainJournal:
    def __init__(self, database: Database, train_id: str) -> None:
        if not train_id or len(train_id) > _MAX_TRAIN_ID_LENGTH:
            raise ValueError('Invalid train ID')
        self.database = database
        self.run_id = f'merge-train:{train_id}'

    def begin(self, details: dict[str, object]) -> None:
        self.record('started', details, previous=None)

    def reserve_proposal(self, branch: str, target: str, base: str, head: str) -> None:
        self.record('publish_intent', {'branch': branch, 'target': target, 'base': base, 'head': head},
                    previous=1, expected=('prepared', {'target': target, 'base': base, 'head': head}))

    def record(self, event: str, details: dict[str, object], *, previous: int | None,
               expected: tuple[str, dict[str, object]] | None = None) -> int:
        """Commit state and event together; never replay an existing train ID."""
        with self.database.connect() as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            state = load_run(conn, self.run_id)
            revision = state['revision'] if state else None
            if revision != previous:
                raise RuntimeError('Train journal changed; reconcile before continuing')
            if expected and (not state or state['phase'] != expected[0] or any(
                state['details'].get(key) != value for key, value in expected[1].items()
            )):
                raise RuntimeError('Train journal does not match the requested candidate')
            next_revision = 0 if revision is None else revision + 1
            snapshot = dict(state or {}, run_id=self.run_id, revision=next_revision)
            snapshot.update(phase=event, details=details)
            if not save_run(conn, snapshot):
                raise RuntimeError('Could not commit train snapshot')
            append_audit(conn, f'merge_train.{event}', actor='merge-train', run_id=self.run_id, details=details)
            return next_revision
