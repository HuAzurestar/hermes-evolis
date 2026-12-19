"""Real Git, durable receipts, CLI and authenticated HTTP on a disposable Profile."""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

import test_dashboard_api_runtime as runtime
import test_merge_train_flow as fixture
import test_merge_train_pack_gate as package
import test_merge_train_surfaces as surfaces
from train_single_fixture import install, prepared

from evolis.connectors.git.merge_train import landing_history
from evolis.core.run_store import publish_json
from evolis.storage.database import Database
from evolis.storage.state import load_run
from evolis.storage.train_dispatch import DispatchIndex
from evolis.storage.train_queue import QueueStorage
from evolis.workflows.merge_train.fleet import Fleet
from evolis.workflows.merge_train.planning import Car
from evolis.workflows.merge_train.queue import RunNode
from evolis.workflows.merge_train.reconciliation import reconcile_car
from evolis.workflows.release_promote.release_policy import REPO

__all__: list[str] = []

_git = fixture.git
_commit = fixture.TrainScenario.commit_file
_REMOTE = 'evolis.connectors.github.merge_train.GitHubTrainVcs._remote_oid'
_RUN = 'a' * 32
_PROMOTION = 'b' * 32
_PACK = 'c' * 32
_BRANCH = 'release-20261211000000-abc'
_TAG = '0.3.41.20261211000000.abc'
_LINES = [f'unique line {i}' for i in range(60)]
_PROJECT = '[project]\nname = "fixture"\nversion = "0.3.41"\nrequires-python = ">=3.10"\n\ndependencies = []'


class ReconciliationFixture(surfaces.discovery.DashboardHTTPCase):
    browser_site = runtime.CombinedDashboardTests.browser_site
    cli = surfaces.TrainSurfaceTests.cli

    def setUp(self):
        super().setUp()
        install(self.root)
        self.repo = self.root / 'reconciliation-fixture'
        self.repo.mkdir()
        _git(self.repo, 'init', '-b', 'develop')
        _git(self.repo, 'remote', 'add', 'origin', f'https://github.com/{REPO}.git')
        _commit(self.repo, 'change.txt', 'base')
        _commit(self.repo, 'shared.txt', '\n'.join(_LINES))
        self.base = _commit(self.repo, 'pyproject.toml', _PROJECT)
        _git(self.repo, 'switch', '-c', _BRANCH)
        self.source = _commit(self.repo, 'change.txt', 'delivered')
        _git(self.repo, 'tag', _TAG)
        _git(self.repo, 'switch', 'develop')
        self.db = Database.for_profile(self.root)
        self.fleet = Fleet(QueueStorage(self.db, 'develop'))
        self.index = DispatchIndex(self.db)
        self.fleet.add(0, RunNode(_RUN, Car(_BRANCH, self.source, fixed_tag=_TAG), status='completed'))
        self.write_run(_RUN, 'evolis-development', 'landing', 'evolis_development_confirm_landing', {
            'ready': True, 'merge_sha': self.source, 'policy': {'repository': REPO, 'base_branch': _BRANCH},
        })
        # Replace only the provider ref transport. All objects, branch movement, receipts, queue and HTTP are real.
        patcher = patch(_REMOTE, side_effect=self.resolve_ref)
        self.addCleanup(patcher.stop)
        self.remote_read = patcher.start()

    def resolve_ref(self, ref):
        return _git(self.repo, 'rev-parse', '--verify', ref)

    def write_run(self, run_id, workflow, task, tool, result, *, checkout_claim='claim'):
        path = self.root / 'evolis' / 'runs' / run_id / 'run.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        events = [
            {'kind': 'task_tool_finished', 'task_name': task, 'tool_name': tool, 'call_id': 'receipt',
             'result': result, 'status': 'ok', 'binding_id': 'binding', 'claim_id': 'claim'},
            {'kind': 'checkout', 'task_name': task, 'action': 'success', 'to': 'S', 'binding_id': 'binding',
             'claim_id': checkout_claim, 'metadata': {'call_id': 'receipt'}},
        ]
        publish_json(path, {'schema': 'evolis.run/v1', 'run_id': run_id, 'revision': len(events),
                            'definition': {'schema': 'evolis.workflow/v1', 'id': workflow,
                                           'tasks': [{'id': task, 'rely': []}]},
                            'workspace': {'repo_dir': str(self.repo)}, 'task_states': {task: 'S'},
                            'decisions': events})

    def plan(self):
        code, result = self.cli('reconcile', _RUN, '--revision', '1')
        assert code == 0
        return result

    def pack(self, base):
        tree = _git(self.repo, 'rev-parse', base + '^{tree}')
        manifest = {'pack_id': _PACK, 'queue_revision': 1, 'target': 'develop', 'base_sha': base,
                    'head_sha': base, 'tree_sha': tree, 'version': '0.3.42', 'ejected': [],
                    'sources': [{'run_id': _RUN, 'head_sha': self.source, 'branch': _BRANCH, 'tag': _TAG}]}
        manifest = prepared(self.root, manifest)
        self.index.record_pack(_PACK, manifest)
        return manifest


class ReconciliationTests(ReconciliationFixture):
    def test_cli_http_gate_and_reconcile_exact_squash(self):
        _git(self.repo, 'merge', '--squash', _BRANCH)
        _git(self.repo, 'commit', '-m', 'Independent squash')
        landing = self.resolve_ref('refs/heads/develop')
        self.pack(landing)
        assert landing != self.source
        assert landing_history(self.repo, self.source, landing).method == 'equivalent_tree_delta'
        site = self.browser_site(self.root, True)
        url = site + '/api/v1/profiles/default/train/dispatch'
        headers = {'Origin': site.removesuffix(runtime.MOUNT), 'Cookie': 'operator=fixture',
                   'Sec-Fetch-Site': 'same-origin', 'X-Evolis-CSRF': self.server.run_action_token}
        with patch('evolis.connectors.github.merge_train.GitHubTrainVcs.fixed_tags', return_value=frozenset()):
            status, error = runtime.post_json(url, {'revision': 1, 'pack_id': _PACK}, headers)
            assert status == 409 and landing in error['message']
            assert self.cli('dispatch', _PACK, '--revision', '1') == (1, {'error': error['message']})
        assert self.index.current('develop') is None
        plan = self.plan()
        assert plan['landing_sha'] == landing and self.fleet.read().plan.ready == (_RUN,)
        command = ('reconcile', _RUN, '--revision', '1', '--apply', plan['plan_id'])
        with patch('evolis.storage.train_queue.append_audit', side_effect=OSError('simulated pre-commit crash')):
            assert self.cli(*command)[0] == 1
        assert self.fleet.read().revision == 1
        code, receipt = self.cli(*command)
        assert code == 0 and receipt['status'] == 'reconciled' and self.cli(*command) == (0, receipt)
        assert self.cli('queue')[1]['ready'] == []
        status, _, body = self.get('/api/v1/profiles/default/train/queue')
        assert status == 200 and json.loads(body) == self.cli('queue')[1]
        assert self.cli('dispatch', _PACK, '--revision', '1')[0] == 1
        assert self.audit() == [self.expected_audit(receipt)]

    def expected_audit(self, receipt):
        return {key: receipt[key] for key in ('base_sha', 'landing_sha', 'method', 'plan_id', 'reviewed_revision',
                                              'promotion_run_id', 'run_id', 'branch', 'source_sha', 'fixed_tag')}

    def audit(self):
        with self.db.connect() as conn:
            rows = conn.execute("SELECT details_json FROM audit_events WHERE event_type='merge_train.queue_changed'")
            return [row['proof'] for (text,) in rows if (row := json.loads(text))['operation'] == 'external_landing']

    def test_historical_gate_ejection_cannot_start_a_new_dispatch_but_bound_owner_can_resume(self):
        (self.repo / 'tests').mkdir()
        _commit(self.repo, 'backend.py', package._BACKEND)
        _commit(self.repo, 'tests/test_gate.py', package._TEST % "not Path('bad').exists()")
        build = '[build-system]\nrequires=[]\nbuild-backend="backend"\nbackend-path=["."]'
        base = _commit(self.repo, 'pyproject.toml', _PROJECT + '\n' + build)
        bad, good = 'd' * 32, 'e' * 32
        for revision, (run_id, name) in enumerate(((bad, 'bad'), (good, 'good')), 1):
            branch = f'release-2026121100000{revision}-abc'
            tag = f'0.3.41.2026121100000{revision}.abc'
            _git(self.repo, 'switch', '-c', branch, base)
            head = _commit(self.repo, name, name)
            _git(self.repo, 'tag', tag)
            self.write_run(run_id, 'evolis-development', 'landing', 'evolis_development_confirm_landing', {
                'ready': True, 'merge_sha': head, 'policy': {'repository': REPO, 'base_branch': branch},
            })
            self.fleet.add(revision, RunNode(run_id, Car(branch, head, fixed_tag=tag), status='completed'))
        _git(self.repo, 'switch', 'develop')
        site = self.browser_site(self.root, True)
        url = site + '/api/v1/profiles/default/train/dispatch'
        headers = {'Origin': site.removesuffix(runtime.MOUNT), 'Cookie': 'operator=fixture',
                   'Sec-Fetch-Site': 'same-origin', 'X-Evolis-CSRF': self.server.run_action_token}
        vcs = 'evolis.connectors.github.merge_train.GitHubTrainVcs'
        with (patch(vcs + '.fixed_tags', return_value=frozenset(_git(self.repo, 'tag').splitlines())),
              patch(vcs + '._remote', side_effect=AssertionError('unexpected network access'))):
            self.assertEqual(self.cli('pack', '--revision', '3', _RUN, bad, good),
                             (1, {'error': 'native_pack_required'}))
            self.assertEqual(self.fleet.read().revision, 3)
            transport = fixture.pack_service.GitHubTrainVcs(self.repo, self.root / 'worktrees', REPO)
            old = fixture.historical_pack(self.root, self.fleet, self.repo, transport, (_RUN, bad, good))
            pack = self.index.pack(old.pack_id)
            assert pack is not None
            self.assertEqual((old.preparation.accepted, pack['ejected'], pack['queue_revision']),
                             ((_RUN, good), [bad], 4))
            self.assertEqual(self.fleet.read().plan.ready, (_RUN, good))
            pack_id = pack['pack_id']
            self.assertEqual(runtime.post_json(url, {'revision': 3, 'pack_id': pack_id}, headers)[0], 409)
            self.assertEqual(runtime.post_json(url, {'revision': 4, 'pack_id': pack_id}, headers)[0], 409)
            self.assertIsNone(self.index.current('develop'))
            self.index.dispatch('develop', 4, pack)
            self.index.bind('develop', pack_id, _PROMOTION)
            status, receipt = runtime.post_json(url, {'revision': 4, 'pack_id': pack_id}, headers)
            self.assertEqual(status, 200, receipt)
            self.assertEqual(self.cli('dispatch', pack_id, '--revision', '4'), (0, receipt))
        self.assertEqual(receipt['run_ids'], [_RUN, good])
        self.assertEqual(receipt['head_sha'], pack['head_sha'])
        self.assertEqual(receipt['tree_sha'], _git(self.repo, 'rev-parse', pack['head_sha'] + '^{tree}'))
        self.assertEqual(_git(self.repo, 'rev-parse', 'develop'), base)
        with self.db.connect() as conn:
            log = load_run(conn, 'merge-train:' + pack_id)
            reservations = conn.execute(
                "SELECT count(*) FROM audit_events WHERE event_type='merge_train.dispatch_reserved'"
            )
            self.assertEqual(reservations.fetchone()[0], 1)
        if log is None:
            self.fail('No durable train journal')
        probes = log['details']['probes']
        suspect = _git(self.repo, 'rev-parse', 'release-20261211000001-abc')
        failed = next(row for row in probes if row['sources'] == [suspect])
        evidence = self.root / 'evolis' / 'train' / 'packs' / pack_id
        report = json.loads((evidence / failed['report']).read_text(encoding='utf-8'))
        self.assertEqual((report['steps'][-1]['step'], report['steps'][-1]['exit_code']), ('unittest', 1))
        self.assertEqual((report['head_sha'], report['status']), (failed['head'], 'failed'))
        self.assertEqual(probes[0]['status'], 'failed')
        self.assertEqual((probes[-1]['head'], probes[-1]['status']), (pack['head_sha'], 'passed'))

    def test_concurrent_reservation_paused_during_live_checks_is_not_replayed(self):
        self.pack(self.base)

        def reserve_then_pause(_root, manifest, _accepted):
            self.index.dispatch('develop', 1, manifest)
            self.fleet.set_pause(1, paused=True, reason='operator hold')

        with patch('evolis.workflows.merge_train.dispatch.check_dispatch_live', side_effect=reserve_then_pause):
            code, result = self.cli('dispatch', _PACK, '--revision', '1')
        self.assertEqual(code, 1)
        self.assertIn('reload', result['error'])
        self.assertEqual(self.fleet.read().revision, 2)
        active = self.index.current('develop')
        if active is None:
            self.fail('Operator hold must not release the reservation')
        self.assertEqual((active['pack_id'], active['queue_revision']), (_PACK, 1))

    def test_target_movement_and_concurrent_apply(self):
        _git(self.repo, 'merge', '--no-ff', '--no-edit', _BRANCH)
        plan = self.plan()
        assert plan['method'] == 'source_ancestor'
        moved = _commit(self.repo, 'target-only.txt', 'new branch tip')
        assert self.cli('reconcile', _RUN, '--revision', '1', '--apply', plan['plan_id'])[0] == 1
        assert self.fleet.read().revision == 1 and self.audit() == []
        current = self.plan()
        assert current['base_sha'] == moved and current['plan_id'] != plan['plan_id']
        barrier = Barrier(2)
        original = Fleet.reconcile_landed

        def together(fleet, run_id, proof):
            barrier.wait(timeout=10)
            return original(fleet, run_id, proof)

        with patch.object(Fleet, 'reconcile_landed', together), ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(reconcile_car, self.root, self.fleet, _RUN, 1, current['plan_id']) for _ in range(2)]
            first, second = (future.result(timeout=20) for future in futures)
        assert first == second and self.fleet.read().revision == 2
        assert self.audit() == [self.expected_audit(first)]

    def test_dispatch_fences_target_movement_during_probe(self):
        self.pack(self.base)
        moved = _commit(self.repo, 'independent.txt', 'new target')
        bases = iter((self.base, moved))
        self.remote_read.side_effect = lambda ref: next(bases) if ref == 'refs/heads/develop' else self.resolve_ref(ref)
        with patch('evolis.connectors.github.merge_train.GitHubTrainVcs.fixed_tags', return_value=frozenset()):
            code, blocked = self.cli('dispatch', _PACK, '--revision', '1')
        assert code == 1 and 'advanced during landing checks' in blocked['error']
        assert self.index.current('develop') is None and self.fleet.read().revision == 1

    def test_process_death_before_commit_and_after_commit(self):
        _git(self.repo, 'merge', '--no-ff', '--no-edit', _BRANCH)
        plan = self.plan()
        receipt_fields = (plan['base_sha'], plan['landing_sha'], plan['method'], plan['plan_id'], 1)
        child = """
import json, os, sys
from pathlib import Path
from unittest.mock import patch
from evolis.storage.database import Database
from evolis.storage.train_queue import QueueStorage
from evolis.workflows.merge_train.fleet import Fleet
from evolis.workflows.merge_train.queue import ExternalLanding
root, car, fields, phase = sys.argv[1:]
fleet = Fleet(QueueStorage(Database.for_profile(Path(root)), 'develop'))
receipt = ExternalLanding(*json.loads(fields))
if phase == 'before':
    with patch('evolis.storage.train_queue.append_audit', side_effect=lambda *a, **kw: os._exit(71)):
        fleet.reconcile_landed(car, receipt)
else:
    fleet.reconcile_landed(car, receipt)
    os._exit(72)
"""
        argv = [sys.executable, '-c', child, str(self.root), _RUN, json.dumps(receipt_fields)]
        assert subprocess.run([*argv, 'before'], check=False, timeout=20).returncode == 71
        assert self.fleet.read().revision == 1 and self.audit() == []
        assert subprocess.run([*argv, 'after'], check=False, timeout=20).returncode == 72
        assert self.fleet.read().revision == 2
        code, receipt = self.cli('reconcile', _RUN, '--revision', '1', '--apply', plan['plan_id'])
        assert code == 0 and receipt['status'] == 'reconciled'
        assert self.audit() == [self.expected_audit(receipt)]

    def test_existing_reservation_wins_against_reconciliation(self):
        self.pack(self.base)
        with patch('evolis.connectors.github.merge_train.GitHubTrainVcs.fixed_tags', return_value=frozenset()):
            assert self.cli('dispatch', _PACK, '--revision', '1')[0] == 0
        _commit(self.repo, 'independent.txt', 'unrelated target advance')
        _git(self.repo, 'cherry-pick', self.source)
        plan = self.plan()
        assert plan['method'] == 'equivalent_tree_delta'
        code, blocked = self.cli('reconcile', _RUN, '--revision', '1', '--apply', plan['plan_id'])
        assert code == 1 and 'reserved dispatch' in blocked['error']
        assert self.fleet.read().revision == 1 and self.audit() == []
        assert self.cli('release', _PACK, '--revision', '1', '--confirm', 'release-unbound')[0] == 0
        code, plan = self.cli('reconcile', _RUN, '--revision', '2')
        assert code == 0 and plan['status'] == 'reviewable'
        assert self.cli('reconcile', _RUN, '--revision', '2', '--apply', plan['plan_id'])[0] == 0

    def test_partial_change_ours_merge_and_unavailable_ref_do_not_mark_landed(self):
        competing = _commit(self.repo, 'change.txt', 'similar but different')
        assert landing_history(self.repo, self.source, competing).method == 'overlapping_history'
        self.pack(competing)
        with patch('evolis.connectors.github.merge_train.GitHubTrainVcs.fixed_tags', return_value=frozenset()):
            code, blocked = self.cli('dispatch', _PACK, '--revision', '1')
        assert code == 1 and 'overlapping_history' in blocked['error']
        assert self.index.current('develop') is None
        _git(self.repo, 'merge', '-s', 'ours', '--no-ff', '--no-edit', _BRANCH)
        assert self.plan()['reason'] == 'unverified_ancestral_merge'
        self.remote_read.side_effect = lambda ref: None if ref == f'refs/tags/{_TAG}' else self.resolve_ref(ref)
        assert self.plan()['reason'] == 'delivery_evidence_unavailable'
        assert self.fleet.read().revision == 1 and self.audit() == []

    def test_native_squash_receipt_requires_exact_committed_provider_facts(self):
        head = _commit(self.repo, 'change.txt', 'delivered with approved context')
        tree = _git(self.repo, 'rev-parse', head + '^{tree}')
        _git(self.repo, 'commit', '--amend', '-m', 'Native squash landing')
        landed = self.resolve_ref('refs/heads/develop')
        _git(self.repo, 'tag', '0.3.42', landed)
        facts = {'ready': True, 'state': 'landing_verified', 'repository': REPO, 'base_branch': 'develop',
                 'source_branch': _BRANCH, 'source_tag': _TAG, 'source_sha': self.source, 'base_sha': self.base,
                 'head_sha': head, 'tree_sha': tree, 'merge_sha': landed, 'fixed_tag': '0.3.42'}
        workflow, task, tool = 'evolis-release-promote', 'land-promote', 'evolis_land_promote'
        self.write_run(_PROMOTION, workflow, task, tool, facts, checkout_claim='other')
        assert self.plan()['reason'] == 'overlapping_history'
        self.write_run(_PROMOTION, workflow, task, tool, facts | {'tree_sha': self.base})
        assert self.plan()['reason'] == 'overlapping_history'
        self.write_run(_PROMOTION, workflow, task, tool, facts)
        plan = self.plan()
        assert (plan['landing_sha'], plan['promotion_run_id'], plan['method']) == (
            landed, _PROMOTION, 'native_promotion_receipt',
        )

    def register_car(self, run_id, stamp, file, text, *, no_pack=False):
        branch, tag = f'release-{stamp}-abc', f'0.3.41.{stamp}.abc'
        _git(self.repo, 'switch', '-c', branch, self.base)
        sha = _commit(self.repo, file, text)
        _git(self.repo, 'tag', tag)
        _git(self.repo, 'switch', 'develop')
        self.fleet.add(self.fleet.read().revision, RunNode(run_id, Car(branch, sha, fixed_tag=tag),
                                                          status='completed', no_pack=no_pack))
        self.write_run(run_id, 'evolis-development', 'landing', 'evolis_development_confirm_landing', {
            'ready': True, 'merge_sha': sha, 'policy': {'repository': REPO, 'base_branch': branch},
        })
        return {'run_id': run_id, 'branch': branch, 'head_sha': sha, 'tag': tag}

    def record_candidate(self, pack_id, source, version):
        base = self.resolve_ref('refs/heads/develop')
        _git(self.repo, 'switch', '--detach', base)
        _git(self.repo, 'merge', '--no-ff', '--no-edit', source['head_sha'])
        head = self.resolve_ref('HEAD')
        tree = _git(self.repo, 'rev-parse', head + '^{tree}')
        _git(self.repo, 'switch', 'develop')
        row = dict(pack_id=pack_id, queue_revision=self.fleet.read().revision, target='develop', base_sha=base,
                   head_sha=head, tree_sha=tree, version=version, ejected=[], sources=[source])
        self.index.record_pack(pack_id, prepared(self.root, row))
        return head

    def test_second_batch_dispatches_after_disjoint_shared_file_change(self):
        self.fleet.remove(1, _RUN)
        first_id, second_id, second_pack = 'd' * 32, 'e' * 32, 'f' * 32
        first = self.register_car(first_id, '20261211000001', 'shared.txt', '\n'.join(['new first line', *_LINES]),
                                  no_pack=True)
        second = self.register_car(second_id, '20261211000002', 'shared.txt',
                                   '\n'.join([*_LINES[:-1], 'change near end']))
        assert self.fleet.read().plan.batches == ((first_id,), (second_id,))
        head = self.record_candidate(_PACK, first, '0.3.42')
        tag_reader = 'evolis.connectors.github.merge_train.GitHubTrainVcs.fixed_tags'
        with patch(tag_reader, return_value=frozenset()):
            assert self.cli('dispatch', _PACK, '--revision', '4')[0] == 0
        active = self.index.bind('develop', _PACK, _PROMOTION)
        _git(self.repo, 'merge', '--ff-only', head)
        self.fleet.finish_dispatch(active, {'status': 'passed', 'fixed_tag': '0.3.42'})
        assert self.fleet.read().plan.batches == ((second_id,),)
        self.record_candidate(second_pack, second, '0.3.43')
        site = self.browser_site(self.root, True)
        headers = {'Origin': site.removesuffix(runtime.MOUNT), 'Cookie': 'operator=fixture',
                   'Sec-Fetch-Site': 'same-origin', 'X-Evolis-CSRF': self.server.run_action_token}
        with patch(tag_reader, return_value=frozenset({'0.3.42'})):
            status, receipt = runtime.post_json(site + '/api/v1/profiles/default/train/dispatch',
                                                {'revision': 5, 'pack_id': second_pack}, headers)
        assert status == 200, receipt
        assert receipt['run_ids'] == [second_id]
        assert landing_history(self.repo, second['head_sha'], head).method == 'disjoint_delivery_history'

    def test_dependency_edit_dispatches_after_version_only_release(self):
        self.fleet.remove(1, _RUN)
        dependency = _PROJECT.replace('[]', '["new-dependency"]')
        source = self.register_car('d' * 32, '20261211000001', 'pyproject.toml', dependency)
        _commit(self.repo, 'independent.txt', 'other release work')
        target = _commit(self.repo, 'pyproject.toml', _PROJECT.replace('0.3.41', '0.3.42'))
        self.record_candidate(_PACK, source, '0.3.43')
        with patch('evolis.connectors.github.merge_train.GitHubTrainVcs.fixed_tags', return_value=frozenset({'0.3.42'})):
            code, receipt = self.cli('dispatch', _PACK, '--revision', '3')
        assert code == 0, receipt
        assert receipt['run_ids'] == [source['run_id']]
        assert landing_history(self.repo, source['head_sha'], target).method == 'disjoint_delivery_history'

    def test_overlap_then_revert_does_not_prove_unlanded(self):
        _git(self.repo, 'merge', '--squash', _BRANCH)
        _git(self.repo, 'commit', '-m', 'External squash')
        _git(self.repo, 'revert', '--no-edit', 'HEAD')
        assert self.plan()['reason'] == 'overlapping_history'
