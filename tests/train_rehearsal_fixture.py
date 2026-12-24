"""Test-only SQLite harness. No caller-supplied database, Profile, shared writer or external transport."""

import hashlib
import json
import shutil
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from evolis.storage.database import MIGRATIONS, Database
from evolis.train.graph import digest
from evolis.train.migration import MigrationSource, reconcile_snapshot
from evolis.train.rehearsal import Rehearsal, prepare_rehearsal
from evolis.train.store import preview_migration

__all__ = ['Drill', 'v3_database']

_SCHEMA = """
CREATE TABLE fence (target TEXT PRIMARY KEY, owner TEXT, epoch INTEGER NOT NULL, stamp TEXT);
INSERT INTO fence VALUES ('develop', NULL, 0, NULL);
CREATE TABLE events (op TEXT PRIMARY KEY, action TEXT NOT NULL, stamp TEXT NOT NULL, epoch INTEGER NOT NULL);
CREATE TABLE facts (op TEXT PRIMARY KEY REFERENCES events(op), payload TEXT NOT NULL);
CREATE TABLE unresolved (op TEXT PRIMARY KEY);
CREATE TRIGGER no_old_update BEFORE UPDATE ON train_queue
 WHEN EXISTS (SELECT 1 FROM fence WHERE target IN (OLD.target, NEW.target) AND owner IS NOT NULL)
 BEGIN SELECT RAISE(ABORT, 'old_writer_fenced'); END;
CREATE TRIGGER no_old_insert BEFORE INSERT ON train_queue
 WHEN EXISTS (SELECT 1 FROM fence WHERE target = NEW.target AND owner IS NOT NULL)
 BEGIN SELECT RAISE(ABORT, 'old_writer_fenced'); END;
CREATE TRIGGER no_old_delete BEFORE DELETE ON train_queue
 WHEN EXISTS (SELECT 1 FROM fence WHERE target = OLD.target AND owner IS NOT NULL)
 BEGIN SELECT RAISE(ABORT, 'old_writer_fenced'); END;
"""


def v3_database(root: Path) -> Database:
    """Pin historical preview and allocation drills to the actual pre-fleet schema."""
    scripts = root / 'v3'
    scripts.mkdir(parents=True, exist_ok=True)
    for name in ('0001_foundation.sql', '0002_trajectory_v1.sql', '0003_train_queue.sql'):
        shutil.copyfile(MIGRATIONS / name, scripts / name)
    return Database(Database.for_profile(root).path, migrations=scripts)


def _owner(db):
    return db.execute("SELECT owner, epoch, stamp FROM fence WHERE target = 'develop'").fetchone()


def _revision(db):
    return db.execute("SELECT revision FROM train_queue WHERE target = 'develop'").fetchone()[0]


def _inventory(db):
    nodes = [row[0] for row in db.execute('SELECT entry FROM archive ORDER BY position')]
    history = [row[0] for row in db.execute('SELECT proof FROM consumed ORDER BY proof')]
    return digest([nodes, history])


def _transition(db, *, op, action, stamp, epoch):
    row = db.execute('SELECT action, stamp, epoch FROM events WHERE op = ?', (op,)).fetchone()
    if row and row != (action, stamp, epoch):
        raise ValueError('operation_conflict')
    return row is not None


def _audit(db, op, action, stamp, epoch):
    db.execute('INSERT INTO events VALUES (?, ?, ?, ?)', (op, action, stamp, epoch))


def _copy(db, plan):
    db.execute('CREATE TABLE archive (position INTEGER PRIMARY KEY, entry TEXT NOT NULL UNIQUE)')
    db.execute('CREATE TABLE consumed (proof TEXT PRIMARY KEY)')
    db.executemany('INSERT INTO archive VALUES (?, ?)', enumerate(plan.archive))
    db.executemany('INSERT INTO consumed VALUES (?)', ((proof,) for proof in plan.history))
    if _inventory(db) != plan.inventory_digest:
        raise ValueError('import_mismatch')


class Drill:
    def __init__(self, nodes):
        self.tmp = TemporaryDirectory()
        self.prepared: dict[str, Rehearsal] = {}
        root = Path(self.tmp.name)
        self.path = root / 'drill.db'
        payload = json.dumps({'nodes': [asdict(node) for node in nodes]})
        with v3_database(root).connect() as src, closing(sqlite3.connect(self.path)) as dest:
            src.execute('INSERT INTO train_queue VALUES (?, ?, ?)', ('develop', 1, payload))
            src.backup(dest)
            dest.execute('PRAGMA journal_mode = DELETE')
            dest.executescript(_SCHEMA)

    def checksum(self):
        return hashlib.sha256(self.path.read_bytes()).hexdigest()

    def preview(self):
        return preview_migration(self.path, snapshot_sha256=self.checksum(), target='develop')

    def prepare(self, evidence):
        # Simulate a settled external journal. The target's unresolved table is a separate
        # last line of defence, checked in the takeover transaction even if the source is clean.
        report = reconcile_snapshot(self.path, snapshot_sha256=self.checksum(), target='develop', evidence=evidence)
        count = len(report['writes'])
        journal = dict(source_id='drill', repository=evidence['repository'], target='develop',
                       operation_count=count, journal_revision=count, evidence_digest=report['evidence_digest'],
                       journal_complete=True, pending_writes=0)

        def observe():
            view = self.preview()
            return dict(journal, revision=view['revision'], manifest_digest=view['manifest_digest'])

        plan = prepare_rehearsal(self.path, snapshot_sha256=self.checksum(), target='develop', evidence=evidence,
                                 source=MigrationSource(observe(), observe))
        self.prepared[plan.report_digest] = plan
        return plan

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path.as_uri() + '?mode=rw', uri=True)) as db, db:
            db.execute('PRAGMA foreign_keys = ON')
            db.execute('BEGIN IMMEDIATE')
            yield db

    def inspect(self):
        with self.transaction() as db:
            tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
            return {'owner': _owner(db), 'revision': _revision(db), 'tables': tables,
                    'inventory': _inventory(db) if ('archive',) in tables else None,
                    'events': db.execute('SELECT * FROM events ORDER BY rowid').fetchall(),
                    'facts': db.execute('SELECT * FROM facts ORDER BY rowid').fetchall()}

    def takeover(self, plan: Rehearsal, *, op, owner, epoch=1):
        stamp = plan.identity(owner=owner, generation=epoch)
        with self.transaction() as db:
            if _transition(db, op=op, action='switch', stamp=stamp, epoch=epoch):
                return 'recorded'
            if plan.target != 'develop' or _owner(db) != (None, epoch - 1, None):
                raise ValueError('stale_owner')
            if self.prepared.get(plan.report_digest) != plan:
                raise ValueError('plan_changed')
            if self.checksum() != plan.snapshot_sha256 or _revision(db) != plan.revision:
                raise ValueError('stale_snapshot')
            if db.execute('SELECT 1 FROM unresolved').fetchone():
                raise ValueError('pending_write')
            _copy(db, plan)
            updated = db.execute("UPDATE fence SET owner=?, epoch=?, stamp=? WHERE target='develop' "
                                 'AND epoch=? AND owner IS NULL', (owner, epoch, stamp, epoch - 1))
            if updated.rowcount != 1:
                raise ValueError('stale_owner')
            _audit(db, op, 'switch', stamp, epoch)
        return 'committed'

    def append(self, *, op, owner, epoch, payload):
        with self.transaction() as db:
            current, generation, stamp = _owner(db)
            if not owner or type(epoch) is not int or (owner, epoch) != (current, generation):
                raise ValueError('stale_owner')
            key = digest([stamp, payload])
            if _transition(db, op=op, action='write', stamp=key, epoch=epoch):
                return 'recorded'
            _audit(db, op, 'write', key, epoch)
            db.execute('INSERT INTO facts VALUES (?, ?)', (op, payload))
        return 'committed'

    def restore(self, plan: Rehearsal, *, op, owner, epoch=1):
        stamp = plan.identity(owner=owner, generation=epoch)
        with self.transaction() as db:
            if _transition(db, op=op, action='restore', stamp=stamp, epoch=epoch + 1):
                return 'recorded'
            if _owner(db) != (owner, epoch, stamp):
                raise ValueError('stale_owner')
            plan.check_return(inventory_digest=_inventory(db), revision=_revision(db),
                              new_facts=db.execute('SELECT COUNT(*) FROM facts').fetchone()[0],
                              unresolved=db.execute('SELECT COUNT(*) FROM unresolved').fetchone()[0])
            db.execute("UPDATE fence SET owner=NULL, epoch=epoch+1, stamp=NULL WHERE target='develop'")
            db.execute("UPDATE train_queue SET revision=revision+1 WHERE target='develop'")
            db.execute('DROP TABLE archive')
            db.execute('DROP TABLE consumed')
            _audit(db, op, 'restore', stamp, epoch + 1)
        return 'committed'
