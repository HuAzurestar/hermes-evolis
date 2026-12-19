"""Local-only start races against independent connections to one disposable Profile."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from evolis.contracts.train_board import DeclareWorkflow, RemoveIntent, SetPolicy
from evolis.core.assets.asset_install import AssetManager
from evolis.core.config.profile import OWNER, OWNER_FILE
from evolis.storage.train_queue import QueueChanged
from evolis.surfaces.train_board import TrainBoard
from evolis.train.graph import HEAT
from evolis.workflows.merge_train.fleet import Fleet

__all__: list[str] = []


def _check(condition):
    if not condition:
        raise AssertionError('Unexpected start journal state')


def _denied(action, reason):
    try:
        action()
    except QueueChanged as error:
        _check(str(error) == reason)
        return
    raise AssertionError('Expected ' + reason)


class StartTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / OWNER_FILE).write_bytes(OWNER)
        AssetManager(self.root).mutate('install', HEAT)
        self.project = str(uuid4())
        self.node = self.declare([])
        self.args: dict = dict(node_id=self.node, generation=1, expected_revision=1, actor='one', key=uuid4().hex)

    def declare(self, parents):
        board = TrainBoard(self.root)
        edit = DeclareWorkflow.model_validate(dict(action='declare', idempotency_key=str(uuid4()),
            expected_revision=board.view['revision'], workflow_id=HEAT, project_id=self.project,
            issue_id=str(uuid4()), after=parents))
        return board.apply(edit, actor='fixture')['resource_ref']

    def journal(self):
        return TrainBoard(self.root).start_journal()

    def reserve(self, **changes):
        return self.journal().reserve(**(self.args | changes))

    def edit(self, *, remove=False):
        board = TrainBoard(self.root)
        fields = dict(node_id=self.node, generation=1, expected_revision=board.view['revision'],
                      idempotency_key=str(uuid4()))
        edit = (RemoveIntent.model_validate(dict(fields, action='remove', confirm='remove-unstarted')) if remove
                else SetPolicy.model_validate(dict(fields, action='set_policy', no_pack=True, priority=1)))
        return board.apply(edit, actor='fixture')

    def test_competing_keys_and_sessions_one_slot(self):
        barrier = Barrier(2)

        def race(actor):
            journal = self.journal()
            barrier.wait(timeout=10)
            try:
                return journal.reserve(self.node, 1, 1, actor=actor, key=uuid4().hex)
            except QueueChanged as error:
                _check(str(error) == 'start_conflict')
                return None

        with ThreadPoolExecutor(2) as pool:
            winner, = [entry for entry in pool.map(race, ['left', 'right']) if entry]
        _check(self.journal().lookup(winner['request']['operation_id']) == winner)
        _check(TrainBoard(self.root).view['revision'] == 1)

    def test_lost_reply_replays_without_creation(self):
        original = self.reserve()
        _check(original == self.reserve())
        _denied(lambda: self.reserve(generation=2), 'start_key_conflict')
        _denied(lambda: self.reserve(key=uuid4().hex), 'start_conflict')
        _check(original['phase'] == 'reserved' and not original['observation'])
        _check(not list((self.root / 'evolis' / 'runs').glob('*/run.json')))

    def test_only_unsent_cancel_allows_new_generation(self):
        op = self.reserve()['request']['operation_id']
        _denied(self.edit, 'start_protected')
        stopped = self.journal().cancel(op)
        _check(stopped['phase'] == 'cancelled' and self.journal().cancel(op) == stopped)
        _denied(lambda: self.journal().mark_unknown(op), 'start_not_reserved')
        _denied(lambda: self.reserve(key=uuid4().hex), 'start_conflict')
        revision = self.edit()['committed_revision']
        replacement = self.reserve(generation=2, expected_revision=revision, key=uuid4().hex)
        _check(replacement['request']['operation_id'] != op and self.reserve() == stopped)

    def test_unknown_survives_restart_pause_cancel_and_late_report(self):
        initial = self.reserve()
        op = initial['request']['operation_id']
        uncertain = self.journal().mark_unknown(op)
        _check(uncertain['phase'] == 'unknown' and self.reserve() == uncertain)
        _denied(lambda: self.journal().mark_unknown(op), 'start_not_reserved')
        _denied(lambda: self.edit(remove=True), 'start_protected')
        _denied(lambda: self.reserve(actor='two'), 'start_conflict')
        fleet = Fleet(TrainBoard(self.root).storage)
        fleet.set_pause(fleet.read().revision, paused=True, reason='fixture')
        _check(self.journal().cancel(op)['phase'] == 'unknown')
        reply = dict(run_id=uuid4().hex, binding_id=uuid4().hex, scope_digest=initial['scope_digest'])
        _denied(lambda: self.journal().observe(op, **(reply | {'scope_digest': 'bad'})), 'start_scope_changed')
        late = self.journal().observe(op, **reply)
        _check(late['cancel_requested'] and late['phase'] == 'reported')
        _check(self.journal().observe(op, **reply) == late and self.reserve() == late)
        _denied(lambda: self.journal().observe(op, **(reply | {'run_id': uuid4().hex})), 'start_observation_conflict')
        _denied(self.edit, 'start_protected')
        _check(TrainBoard(self.root).rows[0]['run_id'] is None)

    def test_audit_failure_rolls_back_slot(self):
        with patch('evolis.storage.train_dispatch.append_audit', side_effect=QueueChanged('audit_failed')):
            _denied(self.reserve, 'audit_failed')
        _check(self.reserve(key=uuid4().hex)['phase'] == 'reserved')

    def test_predecessor_and_stale_board_fence(self):
        stale = self.journal()
        child = self.declare([self.node])
        revision = TrainBoard(self.root).view['revision']
        _denied(lambda: stale.reserve(**self.args), 'stale_revision')
        _denied(lambda: self.reserve(expected_revision=revision, node_id=child), 'start_not_eligible')
        op = self.reserve(expected_revision=revision)['request']['operation_id']
        before = self.journal()
        fleet = Fleet(TrainBoard(self.root).storage)
        fleet.set_pause(fleet.read().revision, paused=True, reason='fixture')
        _denied(lambda: before.mark_unknown(op), 'stale_revision')
        _check(self.journal().cancel(op)['phase'] == 'cancelled')

    def test_cancellation_wins_before_uncertainty_commit(self):
        op = self.reserve()['request']['operation_id']
        journal = self.journal()
        write = journal.storage.record_start

        def cancel_first(entry, *, previous):
            self.journal().cancel(op)
            return write(entry, previous=previous)

        with patch.object(journal.storage, 'record_start', side_effect=cancel_first):
            _denied(lambda: journal.mark_unknown(op), 'start_changed')
        _check(self.journal().lookup(op)['phase'] == 'cancelled')

    def test_same_run_cannot_satisfy_two_nodes(self):
        other = self.declare([])
        revision = TrainBoard(self.root).view['revision']
        first = self.reserve(expected_revision=revision)
        second = self.reserve(expected_revision=revision, node_id=other, key=uuid4().hex)
        run = uuid4().hex

        def report(entry):
            op = entry['request']['operation_id']
            self.journal().mark_unknown(op)
            self.journal().observe(op, scope_digest=entry['scope_digest'], run_id=run, binding_id=uuid4().hex)

        report(first)
        _denied(lambda: report(second), 'start_run_conflict')
        _check(self.journal().lookup(second['request']['operation_id'])['phase'] == 'unknown')

    def test_parallel_replay_and_stale_cancel(self):
        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(lambda _: self.reserve(), range(2)))
        _check(replies[0] == replies[1])
        op = replies[0]['request']['operation_id']
        journal = self.journal()
        write = journal.storage.record_start

        def uncertain_first(entry, *, previous):
            self.journal().mark_unknown(op)
            return write(entry, previous=previous)

        with patch.object(journal.storage, 'record_start', side_effect=uncertain_first):
            _denied(lambda: journal.cancel(op), 'start_changed')
        _check(self.journal().cancel(op)['phase'] == 'unknown')
        _denied(lambda: self.edit(remove=True), 'start_protected')
