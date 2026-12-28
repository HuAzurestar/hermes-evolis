"""Real task dispatch and operator HTTP; only upstream Git delivery checks are fixtures."""

import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from importlib.resources import files
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import test_merge_train_flow as flow
import test_train_board as board

from evolis.connectors.git.merge_train import changed_ranges
from evolis.core.assets.asset_install import CAPABILITIES
from evolis.core.checkout import BUILTIN_ACCEPTANCE, Checkout
from evolis.core.session_binding import Caller, SessionBinding
from evolis.core.task_tools import dispatch_task_tool, preflight_task_tool
from evolis.storage.train_dispatch import DispatchIndex
from evolis.train import intake
from evolis.train.graph import PROMOTE
from evolis.workflows.merge_train.planning import Car, LineRange

__all__: list[str] = []

_FLOW = 'evolis-train-pack'
_TASK = 'pack-intake'
_TOOL = 'train_pack_claim'


class PackFixture(board.discovery.DashboardHTTPCase):
    source_numbers: tuple[int, ...] = (1, 2)
    browser_site = board.BoardTest.browser_site
    cli = board.BoardTest.cli
    post = board.BoardTest.post
    fetch = board.BoardTest.fetch
    intent = board.BoardTest.intent
    change = board.BoardTest.change

    def _use_toolchain_git(self):
        # A single dispatch performs hundreds of real Git reads. Resolve Apple's
        # launcher once per fixture without changing the HTTP deadline or other tools.
        if sys.platform != 'darwin' or shutil.which('git') != '/usr/bin/git':
            return
        try:
            output = subprocess.check_output(['/usr/bin/xcrun', '--find', 'git'], text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return
        git = Path(output.strip())
        if not git.is_absolute() or git.name != 'git' or not git.is_file() or not os.access(git, os.X_OK):
            return
        tools = Path(self.enter_tempdir())
        (tools / 'git').symlink_to(git)
        path = patch.dict('os.environ', PATH=os.pathsep.join([str(tools), *os.get_exec_path()]))
        path.start()
        self.addCleanup(path.stop)

    def fixture(self, issue, number, *, pending=False):
        key = f'{number:032x}'
        suffix = f'20261209000000-{number:03x}'
        branch, tag = 'release-' + suffix, '0.3.31.' + suffix.replace('-', '.')
        flow.git(self.repo, 'switch', '-c', branch, self.base)
        head = flow.TrainScenario.commit_file(self.repo, f'change-{number}', str(number))
        flow.git(self.repo, 'tag', tag)
        flow.git(self.repo, 'switch', 'develop')
        spans = tuple(LineRange(*s) for s in changed_ranges(self.repo, head))
        status = 'pending' if pending else 'completed'
        self.fleet.add(number - 1, board.RunNode(key, Car(branch, head, spans, fixed_tag=tag), status=status))
        path = self.root / 'evolis' / 'runs' / key / 'run.json'
        path.parent.mkdir(parents=True)
        repo = 'HuAzurestar/hermes-evolis'
        binding = dict(kind='task_tool_finished', tool_name='evolis_multica_issue_bind', status='ok',
                       multica_binding=dict(project_id=self.project, issue_id=issue, repository=repo,
                                            issue_url=f"https://example.org/workspace/issues/{issue}",
                                            workspace_id=self.project, connection='fixture',
                                            connection_fingerprint='fixture'))
        scope = dict(task_name='landing', claim_id=uuid4().hex, binding_id=uuid4().hex)
        result = dict(ready=True, merge_sha=head, policy=dict(repository=repo, base_branch=branch))
        call = dict(kind='task_tool_finished', tool_name='evolis_development_confirm_landing', status='ok',
                    call_id=uuid4().hex, result=result, **scope)
        receipt = dict(kind='checkout', action='success', to='S', metadata=dict(call_id=call['call_id']), **scope)
        definition = board.asdict(board.read_workflow_definition(self.root, board.HEAT))
        path.write_text(json.dumps(dict(schema='evolis.run/v1', run_id=key, revision=3, definition=definition,
                                        decisions=[binding, call, receipt], workspace=dict(repo_dir=str(self.repo)),
                                        task_states={t['id']: 'S' for t in definition['tasks']})), encoding='utf-8')
        return key

    def setUp(self):
        super().setUp()
        self._use_toolchain_git()
        for workflow in (board.HEAT, PROMOTE):
            board.AssetManager(self.root).mutate('install', workflow)
        self.site = self.browser_site(self.root, True)
        self.headers = {'Origin': self.site.removesuffix(board.runtime.MOUNT), 'Cookie': 'operator=fixture',
                        'Sec-Fetch-Site': 'same-origin', 'X-Evolis-CSRF': self.server.run_action_token}
        self.project = str(uuid4())
        self.fleet = board.Fleet(board.QueueStorage(board.Database.for_profile(self.root), 'develop'))
        self.repo = self.root / 'source'
        self.repo.mkdir()
        flow.git(self.repo, 'init', '-b', 'develop')
        flow.git(self.repo, 'remote', 'add', 'origin', 'https://github.com/HuAzurestar/hermes-evolis.git')
        self.base = self.seed()
        transport = patch('evolis.connectors.github.merge_train.GitHubTrainVcs._remote_oid',
                          side_effect=lambda ref: flow.git(self.repo, 'rev-parse', '--verify', ref))
        self.addCleanup(transport.stop)
        self.remote = transport.start()
        self.ids = []
        for i in self.source_numbers:
            issue = str(uuid4())
            heat = self.post(self.intent(issue))['resource_ref']
            self.post(self.intent(issue, PROMOTE, [heat]))
            key = self.fixture(issue, i)
            self.ids.append(key)
            self.post(self.change('bind', node_id=heat, generation=1, run_id=key))
        self.request = self.preview()

    def seed(self):
        return flow.TrainScenario.commit_file(self.repo, 'base', 'base')

    def preview(self) -> dict:
        plan = self.cli('assembly', 'show')
        first = plan['batches'][0]
        pins = [{k: item[k] for k in ('node_id', 'generation')} for item in first['cars']]
        op = self.post(self.change('preview', ordered_nodes=pins, expected_target_epoch=plan['target_epoch'],
                                   plan_id=first['plan_id']), 'assembly')
        self.assertEqual(op, self.fetch('operations/' + op['operation_id']))
        return dict(target='develop', queue_revision=plan['queue_revision'],
                    ordered_source_run_ids=[item['source_run_id'] for item in first['cars']],
                    operation_id=op['operation_id'])

    def session(self):
        # Isolated intake-only graph: never advertise a truncated pack workflow as a delivery.
        task = 'train-pack-intake.yaml'
        (self.root / 'task' / task).write_bytes((files('evolis.assets') / 'tasks' / task).read_bytes())
        (self.root / 'workflow' / (_FLOW + '.yaml')).write_text(
            'schema: evolis.workflow/v1\nid: evolis-train-pack\ntasks:\n'
            '  - {id: pack-intake, uses: train-pack-intake, rely: []}\n', encoding='utf-8')
        key = uuid4().hex
        caller = Caller(key, key)
        service = SessionBinding(self.root)
        control = dict(binding=dict(session_id=key, session_key=key, binding_id=uuid4().hex),
                       claims={}, execution_allowed=True)
        created = service.store.create(_FLOW, CAPABILITIES, control=control)
        checkout = Checkout(service, BUILTIN_ACCEPTANCE)
        self.assertTrue(checkout.submit(caller, _TASK, 'claim')['accepted'])

        def invoke(args):
            return dispatch_task_tool(service, caller, _TASK, _TOOL, args)

        def accept(call_id):
            return checkout.submit(caller, _TASK, 'success', {'call_id': call_id})

        return created['run_id'], invoke, accept

    def behind(self, *, bind=True, deferred=False):
        for number, pending in ((3, deferred), (4, True)):
            issue = str(uuid4())
            heat = self.post(self.intent(issue))['resource_ref']
            self.post(self.intent(issue, PROMOTE, [heat]))
            key = self.fixture(issue, number, pending=pending)
            self.ids.append(key)
            self.post(self.change('bind', node_id=heat, generation=1, run_id=key))
        index = DispatchIndex(self.fleet.storage.database)
        pack = uuid4().hex
        pin = self.fleet.read().state.nodes[0].pinned_car()
        front = dict(run_id=self.ids[0], branch=pin.branch, head_sha=pin.head, tag=pin.fixed_tag)
        index.record_pack(pack, dict(pack_id=pack, version='0.3.32', target='develop', queue_revision=4,
                                     base_sha=self.base, sources=[front]))
        saved = index.pack(pack)
        if saved is None:
            self.fail('Missing fixture dispatch')
        edit = self.fleet.storage.snapshot()['board']['last_edit']
        owner = index.dispatch_single('develop', 4, saved, board_edit=edit)
        if bind:
            owner = index.bind('develop', pack, uuid4().hex)
        if deferred:
            self.fleet.complete(4, self.ids[2])
        request = self.preview()
        self.assertEqual(request['ordered_source_run_ids'], self.ids[1:3])
        return index, owner, request


class IntakeTests(PackFixture):
    def test_bound_front_and_deferred_tail_have_independent_owners(self):
        index, owner, request = self.behind(deferred=True)
        preview = self.fetch('assembly')['first_batch_comparison']
        if preview['status'] != 'aligned' or preview['queue_source_run_ids'] != self.ids[1:3]:
            self.fail('Expected confirmed front excluded and deferred source admitted')
        empty = self.fetch('assembly-tail')
        self.assertIsNone(empty['reservation'])
        self.assertEqual(self.get(board._BASE + 'assembly-tail?target=main')[0], 400)
        key, invoke, accept = self.session()
        result = invoke(request)
        self.assertTrue(result.get('ready'), result)
        self.assertEqual(index.current('develop'), owner)
        op = request['operation_id']
        first = self.fetch('assembly/' + op)
        self.assertEqual(first['pack_run_id'], key)
        self.assertFalse(first['dispatchable'])
        self.fleet.complete(4, self.ids[-1])
        later = self.fetch('assembly')
        comparison = later['first_batch_comparison']
        if comparison != dict(status='unavailable', reason='tail_reserved', suggested_action='inspect_tail',
                              preview_source_run_ids=self.ids[1:], queue_source_run_ids=None):
            self.fail('Late fourth source obscured the frozen selection')
        self.fleet.complete(4, self.ids[-1])
        self.assertEqual(self.fetch('assembly'), later)
        self.assertEqual(later['deferred_source_run_ids'], self.ids[2:])
        self.assertEqual(later['dispatch_slot']['promotion_run_id'], owner['promotion_run_id'])
        refreshed = self.preview()
        self.assertEqual(refreshed['ordered_source_run_ids'], self.ids[1:])
        _, other, _ = self.session()
        self.assertIn('error', other(refreshed))
        self.assertEqual(self.get(board._BASE + 'assembly/' + refreshed['operation_id'])[0], 404)
        self.remote.reset_mock()
        self.assertEqual(invoke(request)['selection'], result['selection'])
        self.remote.assert_not_called()
        current = self.cli('assembly', 'selection', op)
        self.assertEqual(current, self.fetch('assembly/' + op))
        self.assertTrue(current['stale'])  # Original preview is old; its pinned reservation remains valid.
        tail = self.fetch('assembly-tail')
        self.assertEqual(tail, self.cli('assembly', 'tail'))
        self.assertEqual(tail['dispatch_slot'], later['dispatch_slot'])
        self.assertEqual(tail['reservation']['operation_id'], op)
        self.assertEqual(tail['reservation']['pack_run_id'], key)
        self.assertEqual(tail['reservation']['cars'], first['cars'])
        self.assertEqual(tail['reservation_revision'], empty['reservation_revision'] + 1)
        self.assertFalse(tail['dispatchable'])
        self.assertFalse({'binding_id', 'claim_id', 'stop_revision', 'tail'} & tail['reservation'].keys())
        self.assertEqual(current['cars'], first['cars'])
        self.assertTrue(accept(result['call_id'])['accepted'])
        self.assertEqual(index.current('develop'), owner)
        self.fleet.finish_dispatch(owner, dict(status='passed', fixed_tag='0.3.32', merge_sha='a' * 40))
        self.assertTrue(self.fetch('assembly/' + op)['stale'])
        self.assertIsNone(self.fetch('assembly-tail')['reservation'])
        self.assertEqual(self.fleet.read().plan.ready, tuple(self.ids[1:]))
        self.assertIsNone(index.current('develop'))

    def test_priority_conflict_is_visible_but_cannot_claim_or_reorder(self):
        last = self.fetch('dag')['nodes'][-1]
        self.post(self.change('set_policy', node_id=last['node_id'], generation=1, priority=10, no_pack=False))
        plan = self.fetch('assembly')
        expected = dict(status='conflict', reason='different_order', suggested_action='review_priorities',
                        preview_source_run_ids=self.ids[::-1], queue_source_run_ids=self.ids)
        if plan != self.cli('assembly', 'show') or plan['first_batch_comparison'] != expected:
            self.fail(plan)
        request = self.preview()
        _, invoke, _ = self.session()
        self.remote.reset_mock()
        if 'error' not in invoke(request):
            self.fail('Conflicting order accepted')
        self.remote.assert_not_called()
        if self.get(board._BASE + 'assembly/' + request['operation_id'])[0] != 404:
            self.fail('A failed intake wrote a selection')
        if self.fleet.read().plan.batches[0] != tuple(self.ids) or self.fetch('assembly')['dispatch_slot']:
            self.fail('Preview changed Fleet order or dispatched')

    def test_unbound_slot_and_slot_retirement_cannot_authorize_intake(self):
        index, active, request = self.behind(bind=False)
        if self.fetch('assembly')['first_batch_comparison']['reason'] != 'unverified_front':
            self.fail('Unbound front was treated as an available tail')
        _, invoke, accept = self.session()
        self.assertIn('error', invoke(request))
        owner = index.bind('develop', active['pack_id'], uuid4().hex)
        self.assertIn('error', invoke(request))
        request = self.preview()
        result = invoke(request)
        self.assertTrue(result.get('ready'), result)
        self.fleet.finish_dispatch(owner, dict(status='failed', fixed_tag='0.3.32'))
        self.assertFalse(accept(result['call_id'])['accepted'])
        self.assertIn('error', invoke(request))
        self.assertTrue(self.fetch('assembly/' + request['operation_id'])['stale'])
        self.assertTrue(self.fleet.read().state.paused)

    def test_tail_policy_change_after_claim_invalidates_reservation(self):
        index, owner, request = self.behind()
        _, invoke, accept = self.session()
        result = invoke(request)
        self.assertTrue(result.get('ready'), result)
        car = result['selection']['cars'][0]
        self.post(self.change('set_policy', node_id=car['node_id'], generation=car['generation'],
                              priority=0, no_pack=True))
        self.assertFalse(accept(result['call_id'])['accepted'])
        self.assertTrue(self.fetch('assembly/' + request['operation_id'])['stale'])
        self.assertEqual(index.current('develop'), owner)

    def test_tail_retirement_mid_probe_cannot_commit_a_selection(self):
        index, owner, request = self.behind()
        _, invoke, _ = self.session()
        verify = intake.verify_sources

        def retire(*args):
            pins = verify(*args)
            self.fleet.finish_dispatch(owner, dict(status='passed', fixed_tag='0.3.32', merge_sha='a' * 40))
            return pins

        with patch.object(intake, 'verify_sources', side_effect=retire):
            self.assertIn('error', invoke(request))
        self.assertIsNone(index.current('develop'))
        self.assertEqual(self.get(board._BASE + 'assembly/' + request['operation_id'])[0], 404)
        self.assertIsNone(self.fleet.storage.snapshot()['tail_holder'])

    def test_tail_claim_rollback_and_competition(self):
        index, owner, request = self.behind()
        actors = [self.session(), self.session()]
        with patch('evolis.storage.train_dispatch.append_audit', side_effect=OSError('lost audit')):
            self.assertIn('error', actors[0][1](request))
        self.assertIsNone(self.fleet.storage.snapshot()['tail_holder'])
        self.assertEqual(self.get(board._BASE + 'assembly/' + request['operation_id'])[0], 404)
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda actor: actor[1](request), actors))
        self.assertEqual(sum(r.get('ready') is True for r in results), 1, results)
        self.assertEqual(self.fleet.storage.snapshot()['tail_holder'], request['operation_id'])
        self.assertEqual(index.current('develop'), owner)

    def test_tail_rejects_advanced_base_before_reserving(self):
        index, owner, request = self.behind()
        _, invoke, _ = self.session()
        flow.TrainScenario.commit_file(self.repo, 'target', 'advanced')
        self.assertEqual(invoke(request).get('error'), 'stale_front_base')
        self.assertIsNone(self.fleet.storage.snapshot()['tail_holder'])
        self.assertEqual(index.current('develop'), owner)

    def test_scope_and_exact_owner(self):
        self.assertIsNone(preflight_task_tool(_FLOW, _TASK, _TOOL, None))
        self.assertIsNotNone(preflight_task_tool(PROMOTE, _TASK, _TOOL, 'git'))
        self.assertIsNotNone(preflight_task_tool(_FLOW, 'pack-gate', _TOOL, 'git'))
        key, invoke, accept = self.session()
        op = self.request['operation_id']
        self.assertEqual(self.get(board._BASE + 'assembly/' + op)[0], 404)
        with patch('evolis.train.intake.verify_sources', wraps=intake.verify_sources) as live:
            self.assertFalse(accept(self.request['operation_id'])['accepted'])
            for change in (dict(target='main'), dict(queue_revision=True), dict(ordered_source_run_ids=self.ids[::-1]),
                           dict(ordered_source_run_ids=self.ids[:1]), dict(operation_id='a' * 32), dict(ready=True)):
                self.assertIn('error', invoke(self.request | change))
            live.assert_not_called()
            result = invoke(self.request)
            self.assertTrue(result.get('ready'), result)
            self.assertEqual(result['selection']['pack_run_id'], key)
            self.assertEqual(result['selection'], invoke(self.request)['selection'])
            live.assert_called_once()
            self.assertTrue(accept(result['call_id'])['accepted'])
        self.assertIsNone(DispatchIndex(self.fleet.storage.database).current('develop'))
        self.assertTrue(self.fetch('assembly')['preview_only'])
        selection = self.fetch('assembly/' + op)
        self.assertEqual(selection, self.cli('assembly', 'selection', op))
        self.assertTrue(not selection['dispatchable'] and (not selection['stale']))
        self.assertEqual(selection['pack_run_id'], key)
        self.assertEqual([car['source_run_id'] for car in selection['cars']], self.ids)
        self.assertFalse({'binding_id', 'claim_id', 'stop_revision'} & selection.keys())
        self.preview()
        stale = self.fetch('assembly/' + op)
        self.assertTrue(stale['stale'] and stale['selection_revision'] == selection['selection_revision'])
        self.assertGreater(stale['current_revision'], stale['selection_revision'])

    def test_competing_runs_only_one_current_receipt(self):
        contenders = [self.session(), self.session()]
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda actor: actor[1](self.request), contenders))
        self.assertEqual(sum(r.get('ready') is True for r in results), 1, results)
        winner = next(r for r in results if r.get('ready'))
        for key, _, accept in contenders:
            if key != winner['selection']['pack_run_id']:
                self.assertFalse(accept(winner['call_id'])['accepted'])

    def test_revision_race_before_commit_and_before_checkout(self):
        _, invoke, accept = self.session()
        def race(*_):
            self.preview()
            return {'base_sha': self.base}

        with patch('evolis.train.intake.verify_sources', side_effect=race):
            self.assertIn('error', invoke(self.request))
        current = self.preview()
        result = invoke(current)
        self.assertTrue(result.get('ready'), result)
        self.preview()
        self.assertFalse(accept(result['call_id'])['accepted'])
        self.assertIn('error', invoke(current))

    def test_interrupted_finish_reuses_exact_saved_selection_without_a_second_live_probe(self):
        key, invoke, _ = self.session()
        storage = self.fleet.storage
        original = board.QueueStorage.claim_preview

        def after_commit(store, selection):
            original(store, selection)
            raise OSError('response lost after commit')

        with patch.object(board.QueueStorage, 'claim_preview', after_commit):
            self.assertIn('error', invoke(self.request))
        saved = storage.read(identity='train-selection:' + self.request['operation_id'])
        if not isinstance(saved, dict):
            self.fail('No committed selection after reply loss')
        self.assertEqual(saved['selection']['pack_run_id'], key)
        self.remote.reset_mock()
        self.assertEqual(invoke(self.request)['selection'], saved['selection'])
        self.remote.assert_not_called()

    def test_target_change_after_claim_does_not_approve_old_selection(self):
        _, invoke, accept = self.session()
        result = invoke(self.request)
        self.assertTrue(result.get('ready'), result)
        flow.TrainScenario.commit_file(self.repo, 'target', 'advanced')
        self.assertFalse(accept(result['call_id'])['accepted'])
        self.assertIsNone(DispatchIndex(self.fleet.storage.database).current('develop'))

    def test_changed_tag_landed_head_and_stale_heat_claim_never_select(self):
        _, invoke, _ = self.session()
        node = self.fleet.read().state.nodes[0]
        pin = node.pinned_car()
        if pin.fixed_tag is None:
            self.fail('Missing fixture fixed tag')
        flow.git(self.repo, 'tag', '-f', pin.fixed_tag, self.base)
        self.assertIn('error', invoke(self.request))
        flow.git(self.repo, 'tag', '-f', pin.fixed_tag, pin.head)
        flow.git(self.repo, 'merge', '--ff-only', pin.head)
        self.assertIn('error', invoke(self.request))
        path = self.root / 'evolis' / 'runs' / node.run_id / 'run.json'
        source = json.loads(path.read_text(encoding='utf-8'))
        source['decisions'][-1]['claim_id'] = uuid4().hex
        path.write_text(json.dumps(source), encoding='utf-8')
        self.remote.reset_mock()
        self.assertEqual(invoke(self.request)['error'], 'invalid_delivery_receipt')
        self.remote.assert_not_called()
        self.assertEqual(self.get(board._BASE + 'assembly/' + self.request['operation_id'])[0], 404)
