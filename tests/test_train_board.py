"""A disposable managed listener, real SQLite transactions and fixture delivery receipts."""

import json
from contextlib import redirect_stdout
from io import StringIO
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from uuid import uuid4

import test_dashboard_api_runtime as runtime
import test_dashboard_discovery as discovery
from test_train_admission import car

from evolis.contracts.train_board import DeclareWorkflow
from evolis.core.assets.asset_install import AssetManager
from evolis.core.workflow import read_workflow_definition
from evolis.storage.database import Database
from evolis.storage.train_dispatch import DispatchIndex
from evolis.storage.train_queue import QueueChanged, QueueStorage
from evolis.surfaces.cli.cli import main
from evolis.surfaces.train_board import TrainBoard
from evolis.train.graph import HEAT, PROMOTE
from evolis.workflows.merge_train.fleet import Fleet
from evolis.workflows.merge_train.queue import RunNode

__all__: list[str] = []

_BASE = '/api/v1/profiles/default/train/'


class BoardTest(discovery.DashboardHTTPCase):
    browser_site = runtime.CombinedDashboardTests.browser_site

    def setUp(self):
        super().setUp()
        assets = AssetManager(self.root)
        for workflow in (HEAT, PROMOTE):
            assets.mutate('install', workflow)
        self.site = self.browser_site(self.root, True)
        self.headers = {'Origin': self.site.removesuffix(runtime.MOUNT), 'Cookie': 'operator=fixture',
                        'Sec-Fetch-Site': 'same-origin', 'X-Evolis-CSRF': self.server.run_action_token}
        self.project = str(uuid4())
        self.fleet = Fleet(QueueStorage(Database.for_profile(self.root), 'develop'))

    def cli(self, *command):
        output = StringIO()
        with redirect_stdout(output):
            code = main(['train', *command, '--profile-root', str(self.root), '--output', 'json'])
        self.assertEqual(code, 0, output.getvalue())
        return json.loads(output.getvalue())

    def fetch(self, leaf):
        status, _, body = self.get(_BASE + leaf)
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def post(self, data, leaf='dag', expected=200):
        status, receipt = runtime.post_json(self.site + _BASE + leaf, data, self.headers)
        self.assertEqual(status, expected, receipt)
        return receipt

    def change(self, action, **kwargs):
        return {'action': action, 'expected_revision': self.fetch('dag')['revision'],
                'idempotency_key': str(uuid4()), **kwargs}

    def intent(self, issue, workflow=HEAT, after=()):
        return self.change('declare', project_id=self.project, issue_id=issue, workflow_id=workflow, after=list(after))

    def fixture(self, issue, number, *, pending=False, key=None, no_pack=False):
        run_id = key or f'{number:032x}'
        path = self.root / 'evolis' / 'runs' / run_id / 'run.json'
        path.parent.mkdir(parents=True)
        definition = asdict(read_workflow_definition(self.root, HEAT))
        event = {'kind': 'task_tool_finished', 'tool_name': 'evolis_multica_issue_bind', 'status': 'ok',
                 'multica_binding': {'project_id': self.project, 'issue_id': issue,
                                     'repository': 'HuAzurestar/hermes-evolis'}}
        path.write_text(json.dumps({'schema': 'evolis.run/v1', 'run_id': run_id, 'revision': 1,
                                   'definition': definition, 'decisions': [event],
                                   'task_states': {t['id']: 'S' for t in definition['tasks']}}), encoding='utf-8')
        node = RunNode(run_id, None) if pending else RunNode(run_id, car(number), status='completed', no_pack=no_pack)
        self.fleet.add(self.fleet.read().revision, node)
        return run_id

    def test_operation_readback_scope_replay_conflict_and_cycle(self):
        issue = str(uuid4())
        payload = self.intent(issue)
        for invalid in ({'Origin': 'https://invalid.example'}, {'X-Evolis-CSRF': ''}):
            self.assertEqual(runtime.post_json(self.site + _BASE + 'dag', payload, self.headers | invalid)[0], 403)
        self.post(payload | {'expected_revision': False}, expected=400)
        self.post(payload | {'run_id': 'a' * 32}, expected=400)
        self.assertEqual(self.get(_BASE + 'assembly?target=main')[0], 400)
        self.assertEqual(self.get(_BASE + 'assembly?target=develop&target=develop')[0], 400)
        receipt = self.post(payload)
        heat = receipt['resource_ref']
        promo = self.post(self.intent(issue, PROMOTE, [heat]))['resource_ref']
        self.assertEqual(self.post(payload), receipt)
        self.assertEqual(self.fetch('operations/' + receipt['operation_id']), receipt)
        self.assertEqual(self.get(_BASE.replace('default', 'evolis') + 'operations/' + receipt['operation_id'])[0], 404)
        self.post(payload | {'priority': 1}, expected=409)
        self.post(payload | {'idempotency_key': str(uuid4())}, expected=409)
        self.post(self.change('set_deps', node_id=heat, generation=1, after=[promo]), expected=400)
        self.assertEqual(self.fetch('dag')['revision'], 2)
        self.assertEqual(self.cli('operations', 'show', receipt['operation_id']), receipt)
        self.assertEqual(self.cli('dag', 'show'), self.fetch('dag'))
        self.assertEqual(self.cli('assembly', 'show'), self.fetch('assembly'))
        self.assertEqual(self.fetch('dag')['nodes'][1]['eligibility']['blocked_by'], [heat])
        waits = self.fetch('assembly')['waiting']
        if [(item['node_id'], item['reason'], item['blocked_by']) for item in waits] != [
                (promo, 'waiting_for_landing', [heat])]:
            self.fail(waits)

    def test_binding_deferred_slot_and_preview_are_not_dispatch(self):
        pins = []
        ids = []
        fourth = str(uuid4())
        tail = '7' * 32
        for number in range(1, 4):
            issue = str(uuid4())
            heat = self.post(self.intent(issue))['resource_ref']
            promo = self.post(self.intent(issue, PROMOTE, [heat]))['resource_ref']
            pins.append({'node_id': promo, 'generation': 1})
            run_id = self.fixture(issue, number)
            ids.append(run_id)
            self.post(self.change('bind', node_id=heat, generation=1, run_id=run_id))
        heat = self.post(self.intent(fourth))['resource_ref']
        fourth_promo = self.post(self.intent(fourth, PROMOTE, [heat]))['resource_ref']
        self.fixture(fourth, 7, pending=True, key=tail)
        self.post(self.change('bind', node_id=heat, generation=1, run_id=tail))
        index = DispatchIndex(self.fleet.storage.database)
        pack = 'b' * 32
        index.record_pack(pack, {'pack_id': pack, 'target': 'develop', 'queue_revision': 4, 'version': '0.3.32',
                                 'sources': [{'run_id': ids[0]}]})
        before = self.fetch('assembly')
        self.assertIsNone(before['dispatch_slot'])
        manifest = index.pack(pack)
        assert manifest is not None
        edit = self.fleet.storage.snapshot()['board']['last_edit']
        index.dispatch_single('develop', 4, manifest, board_edit=edit)
        plan = self.fetch('assembly')
        self.assertGreater(plan['revision'], before['revision'])
        self.check_members(plan, ids, pins)
        request = self.change('preview', ordered_nodes=pins[1:], expected_target_epoch=plan['target_epoch'],
                              plan_id=plan['batches'][0]['plan_id'])
        self.post(request | {'ordered_nodes': pins[:2]}, 'assembly', 409)
        receipt = self.post(request, 'assembly')
        self.assertEqual(self.post(request, 'assembly'), receipt)
        self.assertEqual(self.fetch('operations/' + receipt['operation_id']), receipt)
        self.assertEqual(self.fleet.read().revision, 4)
        self.assertIsNone(self.fetch('assembly')['dispatch_slot']['promotion_run_id'])
        owner = index.bind('develop', pack, 'a' * 32)
        self.assertEqual(self.fetch('dag')['nodes'][1]['run_id'], 'a' * 32)
        self.assertEqual(self.fetch('assembly')['dispatch_slot']['promotion_run_id'], 'a' * 32)
        self.post(request | {'idempotency_key': str(uuid4())}, 'assembly', 409)
        self.fleet.complete(4, tail, car=car(7))
        queued = self.fetch('assembly')
        self.assertEqual(queued['deferred_source_run_ids'], [tail])
        self.assertEqual(queued['dispatch_slot']['promotion_run_id'], 'a' * 32)
        self.assertEqual(queued['batches'][0]['cars'][-1]['node_id'], fourth_promo)
        self.fleet.finish_dispatch(owner, {'status': 'passed', 'fixed_tag': '0.3.32', 'merge_sha': 'c' * 40})
        after = self.fetch('assembly')
        self.assertIsNone(after['dispatch_slot'])
        self.assertEqual(after['deferred_source_run_ids'], [])
        self.assertEqual([c['source_run_id'] for c in after['batches'][0]['cars']], [*ids[1:], tail])
        landed = self.fetch('dag')['nodes'][1]
        self.assertEqual((landed['run_id'], landed['landing_receipt']), ('a' * 32, 'c' * 40))

    def check_members(self, plan, ids, pins):
        self.assertEqual(plan['dispatch_slot']['source_run_ids'], ids[:1])
        self.assertEqual([c['source_run_id'] for c in plan['batches'][0]['cars']], ids[1:])
        self.assertFalse(plan['batches'][0]['dispatchable'])
        members = plan['batches'][0]['members']
        if ([item['source_run_id'] for item in members] != ids[1:]
                or [item['node_id'] for item in members] != [pin['node_id'] for pin in pins[1:]]
                or any(item['workflow_id'] != PROMOTE for item in members)
                or plan['dispatch_slot']['dispatch_receipt'] is not None):
            self.fail('Wrong batch order or fabricated native receipt')

    def test_cross_workflow_requires_landing_and_current_generation(self):
        left, right = str(uuid4()), str(uuid4())
        heat = self.post(self.intent(left))['resource_ref']
        promote = self.post(self.intent(left, PROMOTE, [heat]))['resource_ref']
        successor = self.post(self.intent(right, HEAT, [promote]))['resource_ref']
        run_id = self.fixture(left, 5)
        other = self.fixture(right, 6)
        self.post(self.change('bind', node_id=heat, generation=1, run_id=other), expected=409)
        self.post(self.change('bind', node_id=heat, generation=1, run_id=run_id))
        self.post(self.change('bind', node_id=successor, generation=1, run_id=other), expected=409)
        self.post(self.change('set_policy', node_id=successor, generation=1, no_pack=True, priority=1))
        self.post(self.change('set_deps', node_id=successor, generation=1, after=[]), expected=409)
        self.assertEqual(self.fetch('dag')['nodes'][-1]['eligibility']['blocked_by'], [promote])
        self.assertEqual(self.get(_BASE + 'operations/' + 'a' * 32)[0], 404)

    def test_seven_issues_only_actual_a_and_b_landings_unlock_f_and_g(self):
        pairs = []
        for number in range(1, 8):
            issue = str(uuid4())
            deps = [pairs[0][1], pairs[1][1]] if number in (6, 7) else []
            heat = self.post(self.intent(issue, HEAT, deps))['resource_ref']
            promo = self.post(self.intent(issue, PROMOTE, [heat]))['resource_ref']
            pairs.append((heat, promo))
            if not deps:
                run_id = self.fixture(issue, number)
                self.post(self.change('bind', node_id=heat, generation=1, run_id=run_id))
        before = self.fetch('dag')
        waiting = [pairs[0][1], pairs[1][1]]
        for node in before['nodes'][10::2]:
            self.assertEqual(node['eligibility']['blocked_by'], waiting)
        self.post(self.change('set_policy', node_id=pairs[4][1], generation=1, priority=0, no_pack=True))
        self.assertEqual(self.fetch('dag')['edges'], before['edges'])
        batches = self.fetch('assembly')['batches']
        if ([len(b['cars']) for b in batches] != [3, 1, 1]
                or [b['split_reason'] for b in batches] != [None, 'size_limit', 'no_pack']):
            self.fail(batches)
        index = DispatchIndex(self.fleet.storage.database)
        for number in (1, 2):
            rev = self.fleet.read().revision
            pack = f'{number + 20:032x}'
            index.record_pack(pack, {'pack_id': pack, 'target': 'develop', 'queue_revision': rev,
                                     'version': '0.3.32', 'sources': [{'run_id': f'{number:032x}'}]})
            manifest = index.pack(pack)
            assert manifest is not None
            edit = self.fleet.storage.snapshot()['board']['last_edit']
            index.dispatch_single('develop', rev, manifest, board_edit=edit)
            owner = index.bind('develop', pack, f'{number + 10:032x}')
            self.assertFalse(self.fetch('dag')['nodes'][-2]['eligibility']['eligible'])
            self.fleet.finish_dispatch(owner, {'status': 'passed', 'fixed_tag': '0.3.32', 'merge_sha': f'{number:040x}'})
            for node in self.fetch('dag')['nodes'][10::2]:
                self.assertEqual(node['eligibility']['blocked_by'], waiting[number:])
                self.assertEqual(node['eligibility']['eligible'], number == 2)

    def test_preview_cannot_weaken_legacy_source_policy_or_skip_a_prerequisite(self):
        runs = []
        for number in (1, 2, 3):
            issue = str(uuid4())
            heat = self.post(self.intent(issue))['resource_ref']
            promo = self.post(self.intent(issue, PROMOTE, [heat]))['resource_ref']
            run = self.fixture(issue, number, no_pack=number == 1)
            runs.append(run)
            self.post(self.change('bind', node_id=heat, generation=1, run_id=run))
        plan = self.fetch('assembly')
        self.assertEqual([len(batch['cars']) for batch in plan['batches']], [1, 2])
        self.assertTrue(plan['batches'][0]['cars'][0]['no_pack'])
        old = self.change('preview', ordered_nodes=[{'node_id': car['node_id'], 'generation': car['generation']}
                                                   for car in plan['batches'][1]['cars']],
                          expected_target_epoch=plan['target_epoch'], plan_id=plan['batches'][1]['plan_id'])
        self.fleet.add_dependency(3, runs[2], runs[0])
        self.post(old, 'assembly', 409)
        held = self.fetch('assembly')
        self.assertIn(promo, held['blocked'])
        self.assertEqual(self.cli('assembly', 'show'), held)
        self.assertEqual([len(batch['cars']) for batch in held['batches']], [1, 1])
        self.assertEqual(self.fetch('dag')['nodes'][-1]['eligibility']['reason'], 'unavailable')
        index = DispatchIndex(self.fleet.storage.database)
        pack = 'e' * 32
        index.record_pack(pack, {'pack_id': pack, 'target': 'develop', 'queue_revision': 4, 'version': '0.3.32',
                                 'sources': [{'run_id': runs[0]}]})
        manifest = index.pack(pack)
        assert manifest is not None
        edit = self.fleet.storage.snapshot()['board']['last_edit']
        index.dispatch_single('develop', 4, manifest, board_edit=edit)
        owner = index.bind('develop', pack, 'a' * 32)
        self.assertIn(promo, self.fetch('assembly')['blocked'])
        self.fleet.finish_dispatch(owner, {'status': 'passed', 'fixed_tag': '0.3.32', 'merge_sha': 'c' * 40})
        self.assertEqual([c['source_run_id'] for c in self.fetch('assembly')['batches'][0]['cars']], runs[1:])

    def test_two_editors_cannot_win_same_revision(self):
        commands = [DeclareWorkflow.model_validate(self.intent(str(uuid4()))) for _ in range(2)]
        boards = [TrainBoard(self.root), TrainBoard(self.root)]

        def apply(i):
            try:
                return boards[i].apply(commands[i], actor='operator')['committed_revision']
            except QueueChanged:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(apply, (0, 1)), [None, 1])
        self.assertEqual(len(self.fetch('dag')['nodes']), 1)
