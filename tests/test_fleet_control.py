"""Restart, CAS, rollback and interop with the existing default dispatch owner."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from pydantic import RootModel
from train_rehearsal_fixture import v3_database

from evolis.contracts.train_fleet import FleetCommand, FleetView
from evolis.storage.database import Database
from evolis.storage.train_dispatch import DispatchIndex, QueueChanged
from evolis.storage.train_queue import QueueStorage
from evolis.surfaces.train_board import TrainBoard
from evolis.surfaces.train_control import TrainControl
from evolis.workflows.merge_train.fleet import Fleet
from evolis.workflows.merge_train.planning import Car
from evolis.workflows.merge_train.queue import RunNode

__all__: list[str] = []


def _check(condition):
    if not condition:
        raise AssertionError('Unexpected fleet state')


def _pin(key, _version):
    suffix = key[-3:]
    car = Car('release-20261209000000-' + suffix, 'a' * 40, fixed_tag='0.3.68.20261209000000.' + suffix)
    return RunNode(key, car, status='completed')


def _change(action, prior=None, **fields):
    data = {'action': action, 'idempotency_key': str(uuid4()), 'expected_revision': 0, **fields}
    if prior:
        data.update(train_id=prior['train_id'], expected_revision=prior['revision'])
    return RootModel[FleetCommand].model_validate(data).root


class FleetControlTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.db = Database.for_profile(self.root)

    def view(self, **filters):
        data = TrainBoard.fleet(self.root, **filters)
        return FleetView.model_validate(data).model_dump(mode='json')['trains']

    def send(self, cmd):
        return TrainControl(self.root, 'develop').control_fleet(cmd, actor='test')

    def reject(self, cmd, reason):
        before = self.view()
        try:
            self.send(cmd)
        except QueueChanged as exc:
            _check(str(exc) == reason)
        else:
            self.fail('Expected conflict')
        _check(self.view() == before)

    def add(self, train, number, **fields):
        cmd = _change('add', train, run_id=f'{number:032x}', version='a' * 64, **fields)
        with patch('evolis.surfaces.train_control.resolve', return_value=_pin(f'{number:032x}', '')):
            return self.send(cmd)

    def running(self, name):
        created = self.send(_change('create', name=name, target='develop'))
        loaded = self.add(created, int(name))
        return self.send(_change('resume', loaded))

    def test_blank_draft_and_intersecting_membership_do_not_select_another_database(self):
        _check(not self.view() and not self.db.path.exists())
        p, q = str(uuid4()), str(uuid4())
        cmd = _change('create', name='一期', projects=[p, q, p], profiles=['default', 'qa', 'default'])
        a = self.send(cmd)
        _check(self.send(cmd) == a)
        self.reject(cmd.model_copy(update={'name': 'collision'}), 'idempotency_conflict')
        self.reject(_change('resume', a), 'target_required')
        b = self.send(_change('create', name='二期', projects=[p], profiles=['qa']))
        both = self.view(project=p, profile_id='qa')
        _check({x['train_id'] for x in both} == {a['train_id'], b['train_id']})
        first, = self.view(project=q)
        _check(first['paused'] and first['target'] is None and first['profiles'] == ['default', 'qa'])
        edit = _change('edit', a, name='一期改', target='develop', profiles=['default'], projects=[q])
        current = self.send(edit)
        self.reject(_change('pause', a, reason='stale'), 'stale_revision')
        _check(self.view(profile_id='qa') == self.view(train_id=b['train_id']))
        _check(self.send(cmd) == a and self.send(edit) == current)
        isolated = TrainBoard.fleet(self.root / 'other')
        _check(not isolated['trains'])

    def test_same_target_restart_independent_pause_dag_cycle_and_replay(self):
        a, b = self.running('1'), self.running('2')
        a = self.add(a, 3, after=[f'{1:032x}'], no_pack=True)
        pause = _change('pause', b, reason='hold')
        b = self.send(pause)
        first, = self.view(train_id=a['train_id'])
        second, = self.view(train_id=b['train_id'])
        _check(not first['paused'] and second['paused'] and second['pause_reason'] == 'hold')
        _check(first['batches'] == [[f'{1:032x}'], [f'{3:032x}']])
        self.reject(_change('reserve', b), 'train_not_ready')
        try:
            self.send(_change('dependencies', a, run_id=f'{1:032x}', after=[f'{3:032x}']))
        except ValueError:
            pass
        else:
            self.fail('Cycle accepted')
        _check(self.view(train_id=a['train_id']) == [first])
        resumed = self.send(_change('resume', b))
        _check(self.send(pause) == b and self.view(train_id=b['train_id'])[0]['revision'] == resumed['revision'])
        _check(not self.view(train_id=b['train_id'])[0]['paused'])
        _check(not TrainControl(self.root, 'develop').read('graph')['nodes'])

    def race(self, left, right):
        barrier = Barrier(2)

        def write(cmd):
            barrier.wait(timeout=5)
            try:
                return self.send(cmd)
            except QueueChanged as exc:
                return str(exc)

        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(write, [left, right]))

    def test_concurrent_target_owner_and_exact_release(self):
        a, b = self.running('1'), self.running('2')
        pair = self.race(_change('reserve', a), _change('reserve', b))
        _check(pair.count('target_reserved') == 1)
        won, = [entry for entry in pair if isinstance(entry, dict)]
        lost = a if a['train_id'] != won['train_id'] else b
        _check(all(row['target_busy'] for row in self.view()))
        self.reject(_change('release', lost, reservation=won['operation_id']), 'not_reservation_owner')
        self.reject(_change('release', won, reservation=str(uuid4())), 'not_reservation_owner')
        self.reject(_change('edit', won, name='change', target='main', projects=[], profiles=[]), 'target_reserved')
        held = self.send(_change('pause', won, reason='hold'))
        self.reject(_change('reserve', lost), 'target_reserved')
        self.send(_change('release', held, reservation=won['operation_id']))
        next_owner = self.send(_change('reserve', lost))
        _check(self.view(train_id=lost['train_id'])[0]['reservation'] == next_owner['operation_id'])

    def test_concurrent_cas_and_idempotency(self):
        a = self.running('1')
        edit = _change('pause', a, reason='hold')
        left, right = self.race(edit, edit)
        _check(left == right and isinstance(left, dict))
        pair = self.race(_change('resume', left), _change('resume', left))
        _check(pair.count('stale_revision') == 1)

    def test_default_and_named_target_share_reservation_but_not_queue(self):
        named = self.running('1')
        locked = self.send(_change('reserve', named))
        base = Fleet(QueueStorage(self.db, 'develop'))
        base.add(0, _pin(f'{9:032x}', ''))
        index = DispatchIndex(self.db)
        index.record_pack('p1', dict(pack_id='p1', target='develop', queue_revision=1, sources=[]))
        pack = index.pack('p1')
        if not pack:
            self.fail('Missing pinned manifest')
        try:
            index.dispatch('develop', 1, pack)
        except QueueChanged as exc:
            _check(str(exc) == 'target_reserved')
        else:
            self.fail('Legacy dispatch ignored lock')
        free = self.send(_change('release', locked, reservation=locked['operation_id']))
        index.dispatch('develop', 1, pack)
        self.reject(_change('reserve', free), 'target_reserved')
        legacy, = self.view(train_id='default-develop')
        self.send(_change('pause', legacy, reason='check'))
        _check(base.read().state.paused and not self.view(train_id=named['train_id'])[0]['paused'])
        self.reject(_change('pause', legacy, reason='stale'), 'stale_revision')
        _check(index.current('develop') is not None)

    def test_pre_upgrade_connection_cannot_bypass_branch_fence(self):
        old = v3_database(self.root)
        with old.connect() as conn:
            named = self.running('1')
            self.send(_change('reserve', named))
            conn.execute('INSERT INTO run_state VALUES (?, ?, ?)', ('train-dispatch:main', 0, '{}'))
            for sql in ("INSERT INTO run_state VALUES ('train-dispatch:develop', 0, '{}')",
                        "UPDATE run_state SET run_id='train-dispatch:develop' WHERE run_id='train-dispatch:main'"):
                try:
                    conn.execute(sql)
                except sqlite3.IntegrityError as exc:
                    _check(str(exc) == 'target_reserved')
                else:
                    self.fail('Stale writer bypassed branch fence')
        _check(DispatchIndex(self.db).current('develop') is None)

    def test_old_schema_read_does_not_upgrade(self):
        old = v3_database(self.root)
        Fleet(QueueStorage(old, 'develop')).set_pause(0, paused=True, reason='old')
        before, = self.view()
        with old.connect() as conn:
            _check(conn.execute('PRAGMA user_version').fetchone() == (3,))
        self.send(_change('create', name='other'))
        _check(self.view(train_id='default-develop') == [before])
