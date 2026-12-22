"""Exercise the train with real Git objects and an isolated pull-request transport."""

import os
import subprocess
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from train_single_fixture import install

from evolis.connectors.git.merge_train import assemble, finalize_version, package_version
from evolis.ports import NodeResult, PullRequest, Worktree
from evolis.storage.database import Database
from evolis.storage.state import load_run
from evolis.storage.train_dispatch import DispatchIndex
from evolis.storage.train_queue import QueueStorage
from evolis.workflows.merge_train.delivery import Delivery, DeliveryPolicy, Landing, Proposal
from evolis.workflows.merge_train import pack_service
from evolis.workflows.merge_train.dispatch import LandingBlocked, reserve_dispatch
from evolis.workflows.merge_train.engine import Train
from evolis.workflows.merge_train.fleet import Fleet
from evolis.workflows.merge_train.journal import TrainJournal
from evolis.workflows.merge_train.pack_service import pack_local
from evolis.workflows.merge_train.planning import Car, LineRange
from evolis.workflows.merge_train.prepack import prepare_queue_batch
from evolis.workflows.merge_train.queue import RunNode
from evolis.workflows.merge_train.recovery import FailedLanding, prepare_recovery
from evolis.workflows.release_promote import release_promotion as promotion
from evolis.workflows.release_promote.release_policy import release_plan
from evolis.workflows.release_promote.train_binding import train_changelog

__all__: list[str] = []


def git(path: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603 -- only test-owned refs and paths
        ['git', '-c', f'core.hooksPath={os.devnull}', '-c', 'user.name=Fixture',  # noqa: S607
         '-c', 'user.email=test@example.test', '-c', 'commit.gpgSign=false', *args],
        cwd=path, check=True, capture_output=True, text=True,
    ).stdout.strip()


def historical_pack(root, fleet, repo, vcs, selected, *, gate=None):
    """Build a pre-cutover fixture with the real engine, never via the shipped pack entry."""
    snapshot = fleet.read()
    key = '7' * 32
    directory = root / 'evolis' / 'train' / 'packs' / key
    directory.mkdir(parents=True)
    database = fleet.storage.database

    def finalize(path, target, base):
        version = pack_service.select_version(package_version(path, base), target, vcs.fixed_tags())
        return finalize_version(path, version)

    engine = Train(vcs, gate or pack_service.LocalPackGate(vcs, directory), TrainJournal(database, key), finalize)
    prepared = prepare_queue_batch(fleet, engine, snapshot.revision, selected)
    candidate = prepared.result.candidate
    if candidate is None:
        raise AssertionError('Historical fixture did not produce a candidate')
    pack = pack_service.LocalPack(key, prepared, package_version(repo, candidate.head))
    pack_service._record_manifest(database, repo, snapshot, pack, 'historical-test-only')
    return pack


class TrainScenario(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-b', 'develop')
        self.base = self.commit_file(self.repo, 'pyproject.toml', '[project]\nname = "fixture"\nversion = "0.3.14"')
        self.vcs = Mock()
        self.vcs.resolve_ref.side_effect = lambda ref, **_: git(self.repo, 'rev-parse', '--verify', ref)
        self.vcs.create_worktree.side_effect = self.worktree
        self.vcs.remove_worktree.side_effect = self.remove
        self.vcs.push_branch.side_effect = self.branch
        self.vcs.open_pull_request.side_effect = self.open_pr
        self.prs: list[PullRequest] = []
        self.vcs.get_pull_request.side_effect = lambda number, **_: self.prs[int(number) - 1]
        self.db = Database(self.root / 'storage.sqlite3')
        self.journal = TrainJournal(self.db, 'scenario')
        self.gate = Mock(kind='gate')
        self.gate.execute.side_effect = self.check
        self.train = Train(self.vcs, self.gate, self.journal, self.finalize)

    @staticmethod
    def commit_file(path: Path, name: str, content: str) -> str:
        (path / name).write_text(content + '\n', encoding='utf-8')
        git(path, 'add', '--', name)
        git(path, 'commit', '-m', f'Update {name}')
        return git(path, 'rev-parse', 'HEAD')

    def cars(self, *, bad_index: int | None = None, with_dependency: bool = False) -> tuple[Car, ...]:
        result = []
        car_count = 3
        for number in range(1, car_count + 1):
            branch = f'release-2026120400000{number}-abc'
            git(self.repo, 'switch', '-c', branch, self.base)
            self.commit_file(self.repo, f'car-{number}', 'bad' if number == bad_index else 'ok')
            # Adjacent cars are conservatively related by a declared file range;
            # they change distinct files in Git, so the actual merge is clean.
            tag = '0.3.14.' + branch.removeprefix('release-').replace('-', '.')
            heat_version = tag.replace('0.3.14.', '0.3.14.post').removesuffix('.abc') + '+gabc'
            head = self.commit_file(self.repo, 'pyproject.toml', f'[project]\nname = "fixture"\nversion = "{heat_version}"')
            git(self.repo, 'tag', tag, head)
            parents = (result[0].branch,) if with_dependency and number == 2 else ()
            result.append(Car(branch, head, (LineRange('manifest', number, number + 1),), parents, tag))
        git(self.repo, 'switch', '--detach', self.base)
        return tuple(result)

    def worktree(self, name: str, base: str, **_) -> Worktree:
        path = self.root / name
        git(self.repo, 'worktree', 'add', '--detach', str(path), base)
        return Worktree(path, base)

    def remove(self, tree: Worktree, **_) -> None:
        git(self.repo, 'worktree', 'remove', str(tree.path))

    def finalize(self, path: Path, target: str, base: str) -> str:
        assert target == 'develop'
        previous = package_version(path, base)
        series, patch = previous.rsplit('.', 1)
        return finalize_version(path, f'{series}.{int(patch) + 1}')

    def branch(self, ref: str, sha: str, **_) -> None:
        git(self.repo, 'update-ref', f'refs/heads/{ref}', sha, '0' * 40)

    def open_pr(self, branch: str, target: str, _title: str, _body: str, **_) -> PullRequest:
        head = git(self.repo, 'rev-parse', branch)
        owner = {'full_name': 'isolated/evolis'}
        release_plan({'head': {'ref': branch, 'repo': owner}, 'base': {'ref': target, 'repo': owner}},
                     package_version(self.repo, git(self.repo, 'rev-parse', target)), package_version(self.repo, head))
        index = str(len(self.prs) + 1)
        pr = PullRequest(index, f'https://example.test/pr/{index}', head, target, 'draft')
        self.prs.append(pr)
        return pr

    def check(self, node, context) -> NodeResult:
        head = str(context.inputs['head_sha'])
        files = git(self.repo, 'ls-tree', '--name-only', head).splitlines()
        bad = any(git(self.repo, 'show', f'{head}:{name}') == 'bad' for name in files if name.startswith('car-'))
        return NodeResult('failed' if bad or node.id.endswith('post_merge') else 'succeeded', context.inputs)

    def test_independent_tail_pack_ejects_bad_car_without_blocking_head(self):
        fleet = Fleet(QueueStorage(self.db, 'develop'))
        for index, car in enumerate(self.cars(bad_index=2)):
            fleet.add(index, RunNode(f'run-{index}', replace(car, changes=()), status='completed', no_pack=index == 0))
        self.assertEqual(fleet.read().plan.batches, (('run-0',), ('run-1', 'run-2')))
        result = prepare_queue_batch(fleet, self.train, 3, ('run-1', 'run-2'))
        self.assertEqual(result.revision, 4)
        self.assertEqual(result.accepted, ('run-2',))
        self.assertEqual(result.ejected, ('run-1',))
        assert result.result.candidate is not None
        self.assertEqual(fleet.read().plan.batches, (('run-0',), ('run-2',)))
        self.vcs.push_branch.assert_not_called()

    def test_historical_ejection_preserves_an_existing_two_car_owner_but_cannot_dispatch_again(self):
        database = Database.for_profile(self.root)
        fleet = Fleet(QueueStorage(database, 'develop'))
        selected = ('a' * 32, 'b' * 32, 'c' * 32)
        cars = self.cars(bad_index=2)
        for index, (run_id, car) in enumerate(zip(selected, cars, strict=True)):
            fleet.add(index, RunNode(run_id, replace(car, changes=()), status='completed'))
        self.vcs.fixed_tags.return_value = frozenset()
        with self.assertRaisesRegex(LandingBlocked, 'native_pack_required'):
            pack_local(self.root, fleet, 3, selected)
        pack = historical_pack(self.root, fleet, self.repo, self.vcs, selected, gate=self.gate)

        result = pack.preparation
        assert result.revision == len(selected) + 1
        assert result.accepted == (selected[0], selected[2])
        assert result.ejected == (selected[1],)
        assert fleet.read().plan.ready == result.accepted
        candidate = result.result.candidate
        assert candidate is not None
        assert pack.version == '0.3.15'
        assert git(self.repo, 'show', f'{candidate.head}:car-1') == 'ok'
        assert git(self.repo, 'show', f'{candidate.head}:car-3') == 'ok'
        assert 'car-2' not in git(self.repo, 'ls-tree', '--name-only', candidate.head).splitlines()
        for car in (cars[0], cars[2]):
            git(self.repo, 'merge-base', '--is-ancestor', car.head, candidate.head)
        assert git(self.repo, 'rev-parse', 'develop') == self.base
        live = 'evolis.workflows.merge_train.dispatch'
        with (patch(live + '.source_repository', return_value=self.repo),
              patch('evolis.workflows.merge_train.reconciliation._run_pin',
                    side_effect=lambda _root, run_id: (cars[selected.index(run_id)].branch,
                                                       cars[selected.index(run_id)].head)),
              patch(live + '.GitHubTrainVcs', return_value=self.vcs)):
            with self.assertRaisesRegex(LandingBlocked, 'native_pack_required'):
                reserve_dispatch(self.root, fleet, result.revision, pack.pack_id)
            index = DispatchIndex(database)
            assert index.current('develop') is None
            manifest = index.pack(pack.pack_id)
            assert manifest is not None
            index.dispatch('develop', result.revision, manifest)
            index.bind('develop', pack.pack_id, 'd' * 32)
            reservation = reserve_dispatch(self.root, fleet, result.revision, pack.pack_id)
        assert reservation['head_sha'] == candidate.head
        assert reservation['ejection_reasons'] == {
            selected[1]: 'Isolated local gate failure (details in train evidence)',
        }
        assert tuple(source['run_id'] for source in reservation['sources']) == result.accepted
        self.vcs.push_branch.assert_not_called()
        self.vcs.open_pull_request.assert_not_called()

    def test_local_pack_rebuilds_and_retests_after_target_advance_without_remote_write(self):
        fleet = Fleet(QueueStorage(Database.for_profile(self.root), 'develop'))
        selected = ('a' * 32, 'b' * 32)
        cars = self.cars()[:2]
        for index, (run_id, car) in enumerate(zip(selected, cars, strict=True)):
            fleet.add(index, RunNode(run_id, replace(car, changes=()), status='completed', no_pack=True))
        install(self.root)
        bases = []
        finalize = pack_service.finalize_version

        def advance(path, version):
            bases.append(git(path, 'rev-parse', 'HEAD^1'))
            if len(bases) == 1:
                git(self.repo, 'switch', 'develop')
                self.commit_file(self.repo, 'target-advanced', 'new target tip')
                git(self.repo, 'switch', '--detach', self.base)
            return finalize(path, version)

        self.vcs.fixed_tags.return_value = frozenset()
        module = 'evolis.workflows.merge_train.pack_service'
        with (patch(module + '.source_repository', return_value=self.repo),
              patch(module + '.GitHubTrainVcs', return_value=self.vcs),
              patch('evolis.workflows.merge_train.reconciliation._run_pin',
                    side_effect=lambda _root, key: (cars[selected.index(key)].branch, cars[selected.index(key)].head)),
              patch(module + '.finalize_version', side_effect=advance),
              patch(module + '.LocalPackGate', side_effect=AssertionError('unexpected local gate'))):
            result = pack_local(self.root, fleet, 2, selected[:1], background=True)
            self.assertEqual(pack_local(self.root, fleet, 2, selected[:1]), result)
        tip = git(self.repo, 'rev-parse', 'develop')
        assert bases == [self.base, tip]
        prepared = result.preparation
        assert prepared.accepted == selected[:1] and prepared.result.candidate is not None
        assert prepared.result.candidate.base == tip
        assert git(self.repo, 'show', f'{prepared.result.candidate.head}:target-advanced') == 'new target tip'
        assert result.version == '0.3.15'
        self.vcs.push_branch.assert_not_called()
        self.vcs.open_pull_request.assert_not_called()
        manifest = DispatchIndex(fleet.storage.database).pack(result.pack_id)
        assert manifest is not None and len(manifest['sources']) == 1
        assert manifest['single']['stage'] == 'assembled_pending_verification'
        with patch('evolis.train.promotion._anchor', return_value='fixture-issue'):
            self.exercise_native_dispatch(fleet, result.pack_id, selected[:1], prepared.result.candidate.head)

    def test_exact_historical_multi_owner_can_resume_and_recheck_native_approval(self):
        fleet = Fleet(QueueStorage(Database.for_profile(self.root), 'develop'))
        selected = ('a' * 32, 'b' * 32)
        for index, (run_id, car) in enumerate(zip(selected, self.cars()[:2], strict=True)):
            fleet.add(index, RunNode(run_id, replace(car, changes=()), status='completed'))
        self.vcs.fixed_tags.return_value = frozenset()
        pack = historical_pack(self.root, fleet, self.repo, self.vcs, selected, gate=self.gate)
        index_store = DispatchIndex(fleet.storage.database)
        manifest = index_store.pack(pack.pack_id)
        assert manifest is not None
        index_store.dispatch('develop', 2, manifest)
        index_store.bind('develop', pack.pack_id, 'd' * 32)
        self.exercise_native_dispatch(fleet, pack.pack_id, selected, manifest['head_sha'])

    def exercise_native_dispatch(self, fleet, pack_id, selected, head):
        manifest = DispatchIndex(Database.for_profile(self.root)).pack(pack_id)
        assert manifest is not None and manifest['head_sha'] == head
        dispatch_module = 'evolis.workflows.merge_train.dispatch'
        pins = {row['run_id']: (row['branch'], row['head_sha']) for row in manifest['sources']}
        with (patch(dispatch_module + '.source_repository', return_value=self.repo),
              patch('evolis.workflows.merge_train.reconciliation._run_pin', side_effect=lambda _root, run_id: pins[run_id]),
              patch(dispatch_module + '.GitHubTrainVcs', return_value=self.vcs)):
            first = reserve_dispatch(self.root, fleet, 2, pack_id)
            assert first == reserve_dispatch(self.root, fleet, 2, pack_id)
            args = {'target': 'develop', 'train_pack_id': pack_id}
            plan = self.prepare_native_train(args, selected[0])
            assert plan['ready'] and git(self.repo, 'rev-parse', 'HEAD') == head
            assert [source['run_id'] for source in plan['train']['sources']] == list(selected)
            with self.assertRaisesRegex(ValueError, 'already belongs'):
                self.prepare_native_train(args, selected[-1], run_id='e' * 32)
        self.check_native_draft_approval(plan, manifest)
        authorized_write = Mock()
        _, guard = promotion.train_binding.guard_train_claim(self.root, {'run_id': 'd' * 32}, plan, authorized_write)
        fleet.set_pause(2, paused=True, reason='operator pause while preparing a write')
        with self.assertRaisesRegex(ValueError, 'queue or pause state changed'):
            guard(reserve=True, write_key='draft:' + head)
        authorized_write.assert_not_called()

    def prepare_native_train(self, args, anchor, run_id='d' * 32):
        describe = lambda _root, row: {**row, 'issue': 'POLA-1', 'summary': 'Fixture car'}
        with (patch.object(promotion, '_origin', return_value='HuAzurestar/hermes-evolis'),
              patch.object(promotion.promotion_review, 'pinned_source', return_value=anchor),
              patch.object(promotion, 'from_run', return_value=('release-unused', '0' * 40)),
              patch.object(promotion.train_binding, '_describe', side_effect=describe)):
            return promotion.execute(self.root, {'run_id': run_id}, self.repo, promotion.PREPARE, args, Mock())

    def check_native_draft_approval(self, plan, manifest):
        snapshot = {'definition': {'id': promotion.WORKFLOW}, 'decisions': [],
                    'control': {'claims': {'verify-promote': {'claim_id': 'claimed'}},
                                'binding': {'binding_id': 'binding'}}}
        facts = {**plan, 'head_sha': manifest['head_sha'], 'tree_sha': manifest['tree_sha']}
        authorize = Mock()
        with patch.object(promotion.gh, '_gh', return_value=[]) as api:
            offer = promotion.publish_draft(snapshot, self.repo, facts, authorize)
        assert isinstance(offer, dict)
        assert offer['state'] == 'publish_approval_required'
        assert offer['authorization']['scope']['train'] == facts['train']
        question = offer['clarify']['questions'][0]['question']
        assert all(source['tag'] in question for source in facts['train']['sources'])
        authorize.assert_not_called()
        api.assert_called_once()
        assert not api.call_args.kwargs

    def test_prepare_recovery_preserves_changes_landed_after_train(self):
        cars = self.cars()
        candidate = self.train.prepare_ordered('develop', cars[:2]).candidate
        assert candidate is not None
        git(self.repo, 'switch', 'develop')
        git(self.repo, 'merge', '--no-ff', '--no-edit', candidate.head)
        merged = git(self.repo, 'rev-parse', 'HEAD')
        git(self.repo, 'tag', '0.3.15', merged)
        tip = self.commit_file(self.repo, 'later', 'keep')
        proposal = prepare_recovery(self.vcs, FailedLanding('f' * 32, merged, '0.3.15'), {'0.3.15'})
        assert proposal.candidate.base == tip and proposal.version == '0.3.16'
        tree = git(self.repo, 'ls-tree', '--name-only', proposal.candidate.head).splitlines()
        assert 'later' in tree and not any(name.startswith('car-') for name in tree)
        assert git(self.repo, 'rev-parse', 'develop') == tip
        self.vcs.push_branch.assert_not_called()
        self.vcs.open_pull_request.assert_not_called()

    def test_conflict_with_target_ejects_only_proven_bad_car_and_records_paths(self):
        car, good, _ = self.cars()
        car = self.add_shared_edit(car, 'car')
        git(self.repo, 'switch', 'develop')
        self.commit_file(self.repo, 'shared_file.txt', 'target')
        git(self.repo, 'switch', '--detach', self.base)
        prepared = self.train.prepare_ordered('develop', (car, good))
        assert prepared.accepted == (good,)
        assert prepared.ejected == (car,)
        reason = 'Isolated merge conflict: shared_file.txt'
        assert dict(prepared.ejection_reasons) == {car.branch: reason}
        changelog = train_changelog({'tree_sha': 'd' * 40, 'train': {
            'pack_id': 'e' * 32, 'sources': [], 'ejected': ['f' * 32],
            'ejection_reasons': {'f' * 32: dict(prepared.ejection_reasons)[car.branch]},
        }})
        assert reason in changelog and car.head not in changelog
        with self.db.connect() as conn:
            row = load_run(conn, self.journal.run_id)
        assert row is not None
        assert row['details']['probes'][0]['conflict_files'] == {car.head: ['shared_file.txt']}

    def test_conflict_between_cars_pauses_without_guessing_blame(self):
        cars = self.cars()
        first = self.add_shared_edit(cars[0], 'first')
        second = self.add_shared_edit(cars[1], 'second')
        prepared = self.train.prepare_ordered('develop', (first, second))
        assert prepared.blocked_reason == 'No uniquely isolated failing Run'
        assert not prepared.ejected
        self.vcs.push_branch.assert_not_called()

    def add_shared_edit(self, car: Car, content: str) -> Car:
        git(self.repo, 'switch', car.branch)
        head = self.commit_file(self.repo, 'shared_file.txt', content)
        assert car.fixed_tag is not None
        git(self.repo, 'tag', '--force', car.fixed_tag, head)
        git(self.repo, 'switch', '--detach', self.base)
        return replace(car, head=head)

    def test_three_cars_merge_in_one_pr_and_post_failure_opens_revert(self):
        cars = self.cars()
        prepared = self.train.prepare('develop', cars)
        assert prepared.candidate is not None and prepared.accepted == cars
        proposal = Proposal(prepared.candidate, 'release-promote-develop-test', '0.3.15')
        delivery = Delivery(self.vcs, self.gate, self.journal, DeliveryPolicy(self.verify_landing, self.finalize))
        pr = delivery.publish(proposal, authorize=lambda _p: None)
        tree = self.worktree('landing', self.base)
        merge = assemble(tree.path, self.base, (pr.head_sha,)).head_sha
        self.remove(tree)
        git(self.repo, 'update-ref', 'refs/heads/develop', merge, self.base)
        for car in cars:
            git(self.repo, 'merge-base', '--is-ancestor', car.head, merge)
        revert_pr = delivery.after_landing(Landing(proposal, pr, merge), 'release-promote-develop-revert', '0.3.16',
                                           authorize_recovery=lambda _p: None)
        assert revert_pr is not None and revert_pr.id == '2'
        assert git(self.repo, 'ls-tree', '--name-only', revert_pr.head_sha) == 'pyproject.toml'
        assert git(self.repo, 'rev-parse', 'develop') == merge
        with self.db.connect() as conn:
            names = [row[0] for row in conn.execute('SELECT event_type FROM audit_events ORDER BY event_id')]
        assert names[-2:] == ['merge_train.revert_intent', 'merge_train.revert_pr_open']

    def verify_landing(self, landing: Landing) -> None:
        candidate = landing.proposal.candidate
        assert git(self.repo, 'show', '-s', '--format=%P', landing.merge_sha).split() == [
            candidate.base, candidate.head,
        ]
        assert git(self.repo, 'rev-parse', f'{landing.merge_sha}^{{tree}}') == git(
            self.repo, 'rev-parse', f'{candidate.head}^{{tree}}',
        )

    def test_one_bad_car_isolated_without_publishing(self):
        cars = self.cars(bad_index=3)
        prepared = self.train.prepare('develop', cars)
        assert prepared.candidate is not None and prepared.accepted == cars[:2]
        assert prepared.ejected == cars[2:]
        assert not self.prs and git(self.repo, 'rev-parse', 'develop') == self.base

    def test_bad_dependent_is_ejected_without_ejecting_its_good_prerequisite(self):
        cars = self.cars(bad_index=2, with_dependency=True)
        prepared = self.train.prepare('develop', cars)
        assert not prepared.blocked
        assert prepared.accepted == (cars[0], cars[2])
        assert prepared.ejected == (cars[1],)

    def test_bad_prerequisite_ejects_its_dependent_but_keeps_unrelated_car(self):
        cars = self.cars(bad_index=1, with_dependency=True)
        prepared = self.train.prepare('develop', cars)
        assert not prepared.blocked
        assert prepared.accepted == (cars[2],)
        assert prepared.ejected == cars[:2]

    def test_rejects_changed_base_and_does_not_replay_publish(self):
        prepared = self.train.prepare('develop', self.cars())
        assert prepared.candidate is not None
        proposal = Proposal(prepared.candidate, 'release-promote-develop-test', '0.3.15')
        delivery = Delivery(self.vcs, self.gate, self.journal, DeliveryPolicy(self.verify_landing, self.finalize))
        authorize = Mock()
        git(self.repo, 'switch', 'develop')
        self.commit_file(self.repo, 'later', 'another landing')
        self.assertRaisesRegex(ValueError, 'base moved', delivery.publish, proposal, authorize=authorize)
        self.vcs.push_branch.assert_not_called()
        self.vcs.open_pull_request.assert_not_called()
        self.assertRaisesRegex(RuntimeError, 'reconcile', delivery.publish, proposal, authorize=authorize)

    def test_rejects_a_source_if_its_fixed_tag_moved(self):
        cars = self.cars()
        git(self.repo, 'update-ref', f'refs/tags/{cars[0].fixed_tag}', self.base, cars[0].head)
        self.assertRaisesRegex(ValueError, 'fixed train tag', self.train.prepare, 'develop', cars)
        self.vcs.create_worktree.assert_not_called()
