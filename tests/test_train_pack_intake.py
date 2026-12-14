"""Real task dispatch and operator HTTP; only upstream Git delivery checks are fixtures."""

import json
from concurrent.futures import ThreadPoolExecutor
from importlib.resources import files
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


class IntakeTests(board.discovery.DashboardHTTPCase):
    browser_site = board.BoardTest.browser_site
    cli = board.BoardTest.cli
    post = board.BoardTest.post
    fetch = board.BoardTest.fetch
    intent = board.BoardTest.intent
    change = board.BoardTest.change

    def fixture(self, issue, number):
        key = f'{number:032x}'
        suffix = f'20261209000000-{number:03x}'
        branch, tag = 'release-' + suffix, '0.3.31.' + suffix.replace('-', '.')
        flow.git(self.repo, 'switch', '-c', branch, self.base)
        head = flow.TrainScenario.commit_file(self.repo, f'change-{number}', str(number))
        flow.git(self.repo, 'tag', tag)
        flow.git(self.repo, 'switch', 'develop')
        spans = tuple(LineRange(*s) for s in changed_ranges(self.repo, head))
        self.fleet.add(number - 1, board.RunNode(key, Car(branch, head, spans, fixed_tag=tag), status='completed'))
        path = self.root / 'evolis' / 'runs' / key / 'run.json'
        path.parent.mkdir(parents=True)
        repo = 'HuAzurestar/hermes-evolis'
        binding = dict(kind='task_tool_finished', tool_name='evolis_multica_issue_bind', status='ok',
                       multica_binding=dict(project_id=self.project, issue_id=issue, repository=repo))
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
        self.base = flow.TrainScenario.commit_file(self.repo, 'base', 'base')
        transport = patch('evolis.connectors.github.merge_train.GitHubTrainVcs._remote_oid',
                          side_effect=lambda ref: flow.git(self.repo, 'rev-parse', '--verify', ref))
        self.addCleanup(transport.stop)
        self.remote = transport.start()
        self.ids = []
        for i in (1, 2):
            issue = str(uuid4())
            heat = self.post(self.intent(issue))['resource_ref']
            self.post(self.intent(issue, PROMOTE, [heat]))
            key = self.fixture(issue, i)
            self.ids.append(key)
            self.post(self.change('bind', node_id=heat, generation=1, run_id=key))
        self.request = self.preview()

    def preview(self):
        plan = self.cli('assembly', 'show')
        first = plan['batches'][0]
        pins = [{k: item[k] for k in ('node_id', 'generation')} for item in first['cars']]
        op = self.post(self.change('preview', ordered_nodes=pins, expected_target_epoch=plan['target_epoch'],
                                   plan_id=first['plan_id']), 'assembly')
        self.assertEqual(op, self.fetch('operations/' + op['operation_id']))
        return dict(target='develop', queue_revision=plan['queue_revision'],
                    ordered_source_run_ids=self.ids, operation_id=op['operation_id'])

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
