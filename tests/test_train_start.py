"""Local-only start races against independent connections to one disposable Profile."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from evolis.connectors.git.workspace import EVOLIS_REPO
from evolis.contracts.train_board import BindDelivery, DeclareWorkflow, RemoveIntent, SetPolicy
from evolis.core.assets.asset_install import AssetManager
from evolis.core.config.profile import OWNER, OWNER_FILE
from evolis.core.workflow import read_workflow_definition
from evolis.storage.train_queue import QueueChanged
from evolis.surfaces.train_board import TrainBoard
from evolis.train.graph import HEAT, digest
from evolis.train.start import StartJournal
from evolis.workflows.merge_train.fleet import Fleet
from evolis.workflows.merge_train.queue import RunNode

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
        self.root = Path(tmp.name).resolve()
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


class CreationTests(TestCase):
    """Fixture snapshots and an independent reader; no host or invocation of RunStore.create."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / OWNER_FILE).write_bytes(OWNER)
        AssetManager(self.root).mutate('install', HEAT)
        self.issue: dict = dict(project_id=str(uuid4()), issue_id=str(uuid4()), workspace_id=str(uuid4()),
                                connection='fixture', connection_fingerprint='b' * 64, repository=EVOLIS_REPO)
        edit = DeclareWorkflow.model_validate(dict(action='declare', idempotency_key=str(uuid4()),
            expected_revision=0, workflow_id=HEAT, project_id=self.issue['project_id'],
            issue_id=self.issue['issue_id'], after=[]))
        self.node = TrainBoard(self.root).apply(edit, actor='fixture')['resource_ref']
        self.reader = Mock()
        self.journal = StartJournal(TrainBoard(self.root), creation_reader=self.reader)
        request = self.journal.reserve(self.node, 1, 1, actor='fixture', key=uuid4().hex)
        self.op = request['request']['operation_id']
        self.run_id = uuid4().hex
        self.initial = dict(session_id='first', binding_id=uuid4().hex)
        self.journal.mark_unknown(self.op)
        self.saved = self.journal.observe(self.op, scope_digest=request['scope_digest'], run_id=self.run_id,
                                          binding_id=self.initial['binding_id'])
        self.path = self.root / 'evolis' / 'runs' / self.run_id / 'run.json'
        self.path.parent.mkdir(parents=True)
        self.publish()

    def publish(self):
        definition = asdict(read_workflow_definition(self.root, HEAT))
        origin = dict(schema='train.start/v1', node_id=self.node, generation=1, operation_id=self.op,
                      scope_digest=self.saved['scope_digest'])
        scope = dict(issue=self.issue, repository=EVOLIS_REPO, tracker='multica', review_only=False)
        workspace = dict(base_sha='a' * 40, repo_dir='repo', worktree='tree', git_dir='git', git_common_dir='common')
        created = '2026-01-01T00:00:00+00:00'
        self.snapshot: dict = dict(schema='evolis.run/v1', run_id=self.run_id, initial_binding=self.initial.copy(),
            train_start=origin, created_at=created, definition=definition, workspace=workspace, execution_scope=scope,
            control=dict(binding=self.initial.copy(), execution_allowed=True), revision=0, decisions=[],
            task_states={task['id']: 'C' if task['rely'] else 'P' for task in definition['tasks']})
        self.proof: dict = dict(**origin, run_id=self.run_id, initial_binding=self.initial.copy(),
            profile_digest=digest(str(self.root)), execution_digest=digest(scope), definition_digest=digest(definition),
            workspace_digest=digest(workspace), creation_revision=0, created_at=created, revoked=False)
        self.reader.return_value = [self.proof]
        self.save()

    def save(self):
        self.path.write_text(json.dumps(self.snapshot), encoding='utf-8')

    def verify(self):
        return self.journal.verify_creation(self.op)

    def test_valid_proof_is_read_only_and_replayable(self):
        original = self.path.read_bytes()
        expected = dict(operation_id=self.op, run_id=self.run_id, receipt_digest=digest(self.proof))
        _check(self.verify() == expected and self.verify() == expected)
        self.reader.assert_called_with(self.root, self.op, self.node, 1, self.run_id)
        _check(self.path.read_bytes() == original and self.journal.lookup(self.op) == self.saved)
        _check(TrainBoard(self.root).rows[0]['run_id'] is None)

    def test_no_reader_no_snapshot_or_no_origin(self):
        journal = TrainBoard(self.root).start_journal()
        _denied(lambda: journal.verify_creation(self.op), 'start_authority_unavailable')
        self.path.unlink()
        _denied(self.verify, 'start_evidence_invalid')
        del self.snapshot['train_start']
        self.save()
        _denied(self.verify, 'start_evidence_invalid')

    def test_missing_duplicate_conflicting_or_revoked_authority(self):
        for invalid in ([], [self.proof, self.proof], [dict(self.proof, revoked=True)],
                        [dict(self.proof, profile_digest='c' * 64)], [dict(self.proof, creation_revision=False)],
                        [dict(self.proof, run_id=uuid4().hex)], [dict(self.proof, initial_binding={})]):
            self.reader.return_value = invalid
            _denied(self.verify, 'start_receipt_conflict')
        self.reader.side_effect = [[self.proof], [dict(self.proof, revoked=True)]]
        _denied(self.verify, 'start_receipt_conflict')

    def test_spliced_operation_node_generation_and_scope(self):
        for key, value in (('operation_id', uuid4().hex), ('node_id', uuid4().hex), ('generation', True),
                           ('generation', 2), ('scope_digest', 'a' * 64)):
            self.publish()
            self.snapshot['train_start'][key] = self.proof[key] = value
            self.save()
            _denied(self.verify, 'start_provenance_conflict')

    def test_wrong_issue_review_only_and_connection_drift(self):
        scope = self.snapshot['execution_scope']
        scope['review_only'] = True
        self.save()
        _denied(self.verify, 'start_source_conflict')
        scope['review_only'] = False
        scope['issue'] = dict(self.issue, issue_id=str(uuid4()))
        self.save()
        _denied(self.verify, 'start_source_conflict')
        scope['issue'] = dict(self.issue, connection_fingerprint='f' * 64)
        self.save()
        _denied(self.verify, 'start_receipt_conflict')

    def test_takeover_cannot_substitute_for_initial_owner(self):
        current = dict(session_id='second', binding_id=uuid4().hex)
        self.snapshot['control']['binding'] = current
        self.snapshot.update(revision=1, decisions=[dict(kind='run_takeover', **current)])
        self.save()
        _check(self.verify()['run_id'] == self.run_id)
        self.snapshot['initial_binding'] = current
        self.save()
        _denied(self.verify, 'start_origin_conflict')

    def test_cancellation_before_and_during_verification(self):
        self.snapshot['control']['cancelled'] = {'source': 'fixture'}
        self.save()
        _denied(self.verify, 'start_run_cancelled')
        self.publish()

        def revoke(*_args):
            self.journal.cancel(self.op)
            return [self.proof]

        self.reader.side_effect = revoke
        _denied(self.verify, 'start_changed')
        _denied(self.verify, 'start_not_verifiable')
        _check(self.journal.lookup(self.op)['cancel_requested'])

    def test_unverified_report_cannot_authorize_delivery_binding(self):
        event: dict = dict(kind='task_tool_finished', tool_name='evolis_multica_issue_bind', status='ok',
                     multica_binding=dict(self.issue, connection='another'))
        self.snapshot.update(revision=1, decisions=[event])
        self.save()
        _denied(self.verify, 'start_binding_conflict')
        event['multica_binding'] = self.issue
        self.save()
        fleet = Fleet(TrainBoard(self.root).storage)
        fleet.add(fleet.read().revision, RunNode(self.run_id, None))
        board = TrainBoard(self.root)
        edit = BindDelivery.model_validate(dict(action='bind', node_id=self.node, generation=1,
            run_id=self.run_id, idempotency_key=str(uuid4()), expected_revision=board.view['revision']))
        _check(self.verify()['run_id'] == self.run_id)
        _denied(lambda: board.apply(edit, actor='fixture'), 'start_protected')
        _check(TrainBoard(self.root).view == board.view)

    def test_changed_snapshot_and_missing_reverse_link(self):
        def change(*_args):
            self.snapshot['control']['cancelled'] = {'source': 'fixture'}
            self.save()
            return [self.proof]

        self.reader.side_effect = change
        _denied(self.verify, 'start_changed')
        self.publish()
        read = self.journal.storage.read

        def missing(*, identity):
            return None if identity == 'train-start-run:' + self.run_id else read(identity=identity)

        with patch.object(self.journal.storage, 'read', side_effect=missing):
            _denied(self.verify, 'start_index_conflict')
