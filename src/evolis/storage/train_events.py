"""Signal after, never inside, the authoritative commit."""

from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from pathlib import Path

from ..gateway.train_wake import notify_train  # noqa: TID252 - relocatable Hermes payload
from . import rollups

__all__ = ['notify_run_published', 'train_transaction']


def notify_run_published(root: Path, run_id: str, records: Iterable[Mapping[str, object]] = ()) -> None:
    rollups.notify_run_published(root)
    # A promotion can move the target even if its Run is not on this queue.
    landed = any(r.get('task_name') == 'land-promote' and r.get('to') == 'S' for r in records)
    notify_train(root / 'evolis', '' if landed else run_id)


@contextmanager
def train_transaction(database, target):
    with database.connect() as conn, conn:
        initial = conn.total_changes
        yield conn
        changed = conn.total_changes != initial
    if changed and target == 'develop':
        notify_train(database.path.parent)
