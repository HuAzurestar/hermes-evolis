"""Writer rehearsal on private, disposable SQLite fixtures only."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from threading import Barrier
from unittest import TestCase

from train_rehearsal_fixture import Drill

from evolis.workflows.merge_train.planning import Car
from evolis.workflows.merge_train.queue import RunNode

__all__: list[str] = []

_OWNER = 'worker-a'
_KEY = '1' * 32
_HEAD = 'b' * 40
_TAG = '0.3.29.20261209000000.001'
_SOURCE = dict(run_id=_KEY, head=_HEAD, tag=_TAG)
_MERGE = 'c' * 40
_PROMOTION = 'e' * 32
_LANDING = dict(delivery=_SOURCE, landing_sha=_MERGE, promotion_run_id=_PROMOTION)


class RehearsalTests(TestCase):
    def setUp(self):
        car = Car('release-20261209000000-001', _HEAD, fixed_tag=_TAG)
        landed = RunNode(_KEY, car, status='landed', landing_sha=_MERGE, promotion_run_id=_PROMOTION)
        self.lab = Drill([landed, RunNode('retired', None, status='ejected')])
        self.addCleanup(self.lab.tmp.cleanup)
        self.evidence = dict(repository='HuAzurestar/hermes-evolis', target='develop', deliveries=[_SOURCE],
                             landings=[_LANDING], intents=[], outcomes=[])

    def prepare(self, **changes):
        return self.lab.prepare(self.evidence | {'manifest_digest': self.lab.preview()['manifest_digest']} | changes)

    def reject(self, message, fn, *args, **kwargs):
        try:
            fn(*args, **kwargs)
        except (ValueError, sqlite3.IntegrityError) as exc:
            if message not in str(exc):
                raise
        else:
            self.fail(f'Expected {message}')

    def equal(self, actual, expected):
        if actual != expected:
            self.fail(f'{actual!r} != {expected!r}')

    def test_legacy_connection_open_before_switch_cannot_mutate(self):
        plan = self.prepare()
        with closing(sqlite3.connect(self.lab.path, isolation_level=None)) as legacy:
            self.equal(legacy.execute('SELECT revision FROM train_queue').fetchone(), (1,))
            self.lab.takeover(plan, op='switch', owner=_OWNER)
            before = self.lab.inspect()
            self.equal(before['inventory'], plan.inventory_digest)
            self.equal(len(plan.archive), len(self.lab.preview()['entries']))
            self.equal(len(plan.history), 1)
            for stmt in ["UPDATE train_queue SET revision=2 WHERE target='develop' AND revision=1",
                         "INSERT OR REPLACE INTO train_queue VALUES ('develop',2,'{}')",
                         "DELETE FROM train_queue WHERE target='develop'"]:
                self.reject('old_writer_fenced', legacy.execute, stmt)
            self.equal(self.lab.inspect(), before)
            legacy.execute("INSERT INTO train_queue VALUES ('main',1,'{}')")
            self.equal(legacy.execute("SELECT revision FROM train_queue WHERE target='main'").fetchone(), (1,))

    def test_one_of_two_simultaneous_owners_commits(self):
        barrier = Barrier(2, timeout=10)
        plan = self.prepare()

        def contender(owner):
            barrier.wait()
            try:
                return self.lab.takeover(plan, op=owner, owner=owner)
            except ValueError as exc:
                return str(exc)

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(contender, ('alice', 'bob')))
        self.equal(sorted(outcomes), ['committed', 'stale_owner'])
        current = self.lab.inspect()
        winner = ('alice', 'bob')[outcomes.index('committed')]
        self.equal(current['owner'][0], winner)
        self.equal(len(current['events']), 1)
        self.equal(current['inventory'], plan.inventory_digest)

    def test_lost_commit_reply_and_write_replays_have_exactly_one_event(self):
        plan = self.prepare()
        self.lab.takeover(plan, op='switch', owner=_OWNER)
        self.equal(self.lab.takeover(plan, op='switch', owner=_OWNER), 'recorded')
        self.reject('operation_conflict', self.lab.takeover, plan, op='switch', owner='other')
        write = dict(op='persist', owner=_OWNER, epoch=1, payload='offline-fact')
        self.reject('stale_owner', self.lab.append, **(write | {'owner': 'other'}))
        self.reject('stale_owner', self.lab.append, **(write | {'epoch': 2}))
        self.equal(self.lab.append(**write), 'committed')
        self.equal(self.lab.append(**write), 'recorded')
        self.reject('operation_conflict', self.lab.append, **(write | {'payload': 'drift'}))
        state = self.lab.inspect()
        self.equal(state['facts'], [('persist', 'offline-fact')])
        self.equal([r[1] for r in state['events']], ['switch', 'write'])
        self.reject('forward_repair_required', self.lab.restore, plan, op='return', owner=_OWNER)
        self.equal(self.lab.inspect(), state)

    def test_abort_after_copy_and_fence_rolls_back_schema_rows_and_owner(self):
        with self.lab.transaction() as db:
            db.execute("CREATE TRIGGER inject BEFORE INSERT ON events BEGIN SELECT RAISE(ABORT,'audit_fault'); END")
        plan = self.prepare()
        before = self.lab.inspect()
        self.reject('audit_fault', self.lab.takeover, plan, op='switch', owner=_OWNER)
        self.equal(self.lab.inspect(), before)
        self.equal(self.lab.checksum(), plan.snapshot_sha256)
        with self.lab.transaction() as db:
            db.execute('DROP TRIGGER inject')
        self.reject('stale_snapshot', self.lab.takeover, plan, op='switch', owner=_OWNER)
        self.equal(self.lab.takeover(self.prepare(), op='switch', owner=_OWNER), 'committed')

    def test_failed_restore_keeps_archive_and_old_writer_fenced(self):
        plan = self.prepare()
        self.lab.takeover(plan, op='switch', owner=_OWNER)
        with self.lab.transaction() as db:
            db.execute("CREATE TRIGGER inject BEFORE INSERT ON events BEGIN SELECT RAISE(ABORT,'audit_fault'); END")
        before = self.lab.inspect()
        self.reject('audit_fault', self.lab.restore, plan, op='return', owner=_OWNER)
        self.equal(self.lab.inspect(), before)
        with self.lab.transaction() as db:
            self.reject('old_writer_fenced', db.execute, 'DELETE FROM train_queue')

    def test_clean_return_advances_epoch_and_revision_without_replaying_switch(self):
        plan = self.prepare()
        self.lab.takeover(plan, op='switch', owner=_OWNER)
        self.equal(self.lab.restore(plan, op='return', owner=_OWNER), 'committed')
        self.equal(self.lab.restore(plan, op='return', owner=_OWNER), 'recorded')
        self.equal(self.lab.takeover(plan, op='switch', owner=_OWNER), 'recorded')
        state = self.lab.inspect()
        self.equal((state['owner'], state['revision'], state['inventory']), ((None, 2, None), 2, None))
        self.equal([row[1] for row in state['events']], ['switch', 'restore'])
        with self.lab.transaction() as db:
            self.equal(db.execute('UPDATE train_queue SET revision=2 WHERE revision=1').rowcount, 0)
            self.equal(db.execute('UPDATE train_queue SET revision=3 WHERE revision=2').rowcount, 1)
        self.reject('stale_owner', self.lab.takeover, plan, op='late', owner=_OWNER)
        new = self.prepare()
        self.equal(new.inventory_digest, plan.inventory_digest)
        self.lab.takeover(new, op='again', owner=_OWNER, epoch=3)
        self.reject('stale_owner', self.lab.append, op='old', owner=_OWNER, epoch=1, payload='delayed')
        self.reject('stale_owner', self.lab.restore, plan, op='old-return', owner=_OWNER)
        self.equal(self.lab.inspect()['owner'][1], 3)

    def test_pending_before_or_after_takeover_forbids_transition(self):
        with self.lab.transaction() as db:
            db.execute("INSERT INTO unresolved VALUES ('unknown')")
        self.reject('pending_write', self.lab.takeover, self.prepare(), op='switch', owner=_OWNER)
        self.equal(self.lab.inspect()['events'], [])
        with self.lab.transaction() as db:
            db.execute('DELETE FROM unresolved')
        plan = self.prepare()
        self.lab.takeover(plan, op='switch', owner=_OWNER)
        with self.lab.transaction() as db:
            db.execute("INSERT INTO unresolved VALUES ('unknown')")
        self.reject('forward_repair_required', self.lab.restore, plan, op='return', owner=_OWNER)
        self.equal(self.lab.inspect()['owner'][0], _OWNER)

    def test_missing_receipts_and_unknown_outcomes_never_stage_an_import(self):
        before = self.lab.inspect()
        intent = dict(operation_id='lost', kind='merge', attempt=1, head_sha='d' * 40,
                      base_sha='f' * 40, members=[_SOURCE])
        self.reject('missing_outcome', self.prepare, intents=[intent])
        self.reject('missing_landing', self.prepare, landings=[])
        self.reject('evidence_scope_changed', self.prepare, manifest_digest='0' * 64)
        self.equal(self.lab.inspect(), before)

    def test_forged_plan_or_late_old_commit_cannot_be_imported(self):
        plan = self.prepare()
        self.reject('plan_changed', self.lab.takeover, replace(plan, archive=()), op='switch', owner=_OWNER)
        with self.lab.transaction() as db:
            db.execute('UPDATE train_queue SET revision=revision+1')
        self.reject('stale_snapshot', self.lab.takeover, plan, op='switch', owner=_OWNER)
        self.equal(self.lab.inspect()['events'], [])
        self.equal(self.lab.takeover(self.prepare(), op='switch', owner=_OWNER), 'committed')

    def test_inventory_drift_prevents_lossy_return(self):
        plan = self.prepare()
        self.lab.takeover(plan, op='switch', owner=_OWNER)
        self.reject('stale_owner', self.lab.restore, replace(plan, history=()), op='return', owner=_OWNER)
        with self.lab.transaction() as db:
            db.execute('DELETE FROM consumed')
        self.reject('inventory_changed', self.lab.restore, plan, op='return', owner=_OWNER)
        self.equal(self.lab.inspect()['owner'][0], _OWNER)
