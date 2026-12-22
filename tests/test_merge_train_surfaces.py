"""Exercise CLI and versioned HTTP against the same disposable train state."""

import json
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

import test_dashboard_api_runtime as runtime
import test_dashboard_discovery as discovery
from train_single_fixture import install, prepared

from evolis.contracts.dashboard_train import TrainGraph, TrainPlan
from evolis.storage.database import Database
from evolis.storage.train_dispatch import DispatchIndex
from evolis.storage.train_queue import QueueStorage
from evolis.surfaces.cli.cli import main
from evolis.workflows.merge_train.fleet import Fleet
from evolis.workflows.merge_train.planning import Car
from evolis.workflows.merge_train.queue import RunNode

__all__: list[str] = []


class TrainSurfaceTests(discovery.DashboardHTTPCase):
    browser_site = runtime.CombinedDashboardTests.browser_site

    def cli(self, *command, root=None):
        output = StringIO()
        with redirect_stdout(output):
            code = main(['train', *command, '--profile-root', str(root or self.root), '--output', 'json'])
        return code, json.loads(output.getvalue())

    def test_revision_and_authorization_across_real_listener_and_cli(self):
        site = self.browser_site(self.root, True)
        base = '/api/v1/profiles/default/train'
        headers = {'Origin': site.removesuffix(runtime.MOUNT), 'Cookie': 'operator=fixture',
                   'Sec-Fetch-Site': 'same-origin', 'X-Evolis-CSRF': self.server.run_action_token}
        payload = {'action': 'pause', 'revision': 0, 'reason': 'operator rehearsal'}
        assert runtime.post_json(self.server.url + base + '/pause', payload, {
            'Origin': self.server.url, 'X-Evolis-CSRF': self.server.run_action_token,
        })[0] == 403
        for invalid in ({'X-Evolis-CSRF': ''}, {'Origin': 'https://wrong.example.test'}):
            assert runtime.post_json(site + base + '/pause', payload, headers | invalid)[0] == 403
        for malformed in ({'revision': True}, {'revision': '0'}, {'action': 'resume'}):
            assert runtime.post_json(site + base + '/pause', payload | malformed, headers)[0] == 400
        status, paused = runtime.post_json(site + base + '/pause', payload, headers)
        assert status == 200 and paused['paused'] and paused['revision'] == 1
        assert self.cli('config', 'show') == (0, paused)
        assert runtime.post_json(site + base + '/pause', payload, headers)[0] == 409
        code, resumed = self.cli('resume', '--revision', '1')
        assert code == 0 and not resumed['paused'] and resumed['revision'] == 2
        status, _, body = self.get(base + '/config')
        assert status == 200 and json.loads(body) == resumed
        assert self.get(base + '/queue?target=main&target=develop')[0] == 400
        other = self.get('/api/v1/profiles/evolis/train/config')
        assert other[0] == 200 and json.loads(other[2])['revision'] == 0

    def test_graph_mutates_revisioned_queue_and_exposes_both_methods(self):
        site = self.browser_site(self.root, True)
        base = '/api/v1/profiles/default/train'
        headers = {'Origin': site.removesuffix(runtime.MOUNT), 'Cookie': 'operator=fixture',
                   'Sec-Fetch-Site': 'same-origin', 'X-Evolis-CSRF': self.server.run_action_token}
        run_id = 'a' * 32
        payload = {'action': 'add', 'revision': 0, 'run_id': run_id}
        assert runtime.post_json(site + base + '/graph', payload, headers)[0] == 404
        car = Car('release-20261209000000-aaa', 'b' * 40, fixed_tag='0.3.32.20261209000000.aaa')
        with patch('evolis.surfaces.train_control.register_source', return_value=RunNode(run_id, car, status='completed')):
            status, added = runtime.post_json(site + base + '/graph', payload, headers)
        assert status == 200 and TrainGraph.model_validate(added).nodes[0].head_sha == car.head
        assert self.cli('graph', 'show') == (0, added)
        queued = self.get(base + '/plan')
        assert queued[0] == 200 and TrainPlan.model_validate_json(queued[2]).batches == [[run_id]]
        assert runtime.post_json(site + base + '/eject', {'revision': 1, 'run_id': run_id, 'confirm': 'eject'},
                                 headers)[0] == 200
        assert self.cli('plan', '--dry-run')[1]['blocked'][0]['reason'] == 'ejected'
        spec = json.loads(self.get('/openapi.json')[2])['paths']['/api/v1/profiles/{profile}/train/graph']
        assert set(spec) == {'get', 'post'} and spec['post']['security'] == [{'DashboardCsrf': []}]

    def test_planning_and_attaching_a_dag_node_do_not_create_or_queue_runs(self):
        site = self.browser_site(self.root, True)
        base = '/api/v1/profiles/evolis/train'
        profile = self.root / 'profiles' / 'evolis'
        headers = {'Origin': site.removesuffix(runtime.MOUNT), 'Cookie': 'operator=fixture',
                   'Sec-Fetch-Site': 'same-origin', 'X-Evolis-CSRF': self.server.run_action_token}
        parent, child = 'b' * 32, 'c' * 32
        status, parent_plan = runtime.post_json(site + base + '/graph', {
            'action': 'plan', 'revision': 0, 'run_id': parent, 'no_pack': True,
        }, headers)
        assert status == 200 and parent_plan['dag']['startable'] == [parent]
        assert parent_plan['dag']['nodes'][0]['source_run_id'] is None
        assert not (profile / 'evolis' / 'runs' / parent).exists()
        assert self.cli('graph', 'plan', '--revision', '1', child, root=profile)[0] == 0
        dependency = {'action': 'dep', 'revision': 2, 'run_id': child, 'after': parent}
        status, attached_edge = runtime.post_json(site + base + '/graph', dependency, headers)
        assert status == 200
        assert runtime.post_json(site + base + '/graph', dependency, headers)[0] == 409
        assert self.cli('graph', 'show', root=profile) == (0, attached_edge)
        assert self.cli('graph', 'dep', '--revision', '2', child, parent, root=profile)[0] == 1
        assert attached_edge['dag']['startable'] == [parent]
        with patch('evolis.surfaces.train_control.register_source', return_value=RunNode(self.run_id, None)):
            status, attached = runtime.post_json(site + base + '/graph', {
                'action': 'attach', 'revision': 3, 'run_id': parent, 'replacement': self.run_id,
            }, headers)
        assert status == 200 and self.cli('graph', 'show', root=profile) == (0, attached)
        assert attached['dag']['startable'] == []
        source, successor = attached['dag']['nodes']
        assert source['lifecycle'] == 'running' and source['no_pack']
        assert source['downstream'] == [child] and successor['after'] == [self.run_id]
        status, _, body = self.get(base + '/plan')
        assert status == 200 and json.loads(body)['assembly'] == {'batches': []}
        tail = 'd' * 32
        assert self.cli('graph', 'plan', '--revision', '4', tail, root=profile)[0] == 0
        code, saved = self.cli('graph', 'dep', '--revision', '5', tail, child, root=profile)
        assert code == 0 and json.loads(self.get(base + '/graph')[2]) == saved

    def test_pack_checks_revision_and_batch_before_resolving_git_sources(self):
        site = self.browser_site(self.root, True)
        url = site + '/api/v1/profiles/default/train/pack'
        headers = {'Origin': site.removesuffix(runtime.MOUNT), 'Cookie': 'operator=fixture',
                   'Sec-Fetch-Site': 'same-origin', 'X-Evolis-CSRF': self.server.run_action_token}
        run_id = 'a' * 32
        with patch('evolis.workflows.merge_train.pack_service.source_repository') as source:
            assert runtime.post_json(url, {'revision': 1, 'run_ids': [run_id]}, headers)[0] == 409
            assert runtime.post_json(url, {'revision': 0, 'run_ids': [run_id]}, headers)[0] == 400
            assert self.cli('pack', '--revision', '0', run_id)[0] == 1
        source.assert_not_called()

    def test_dispatch_commits_once_and_cli_reads_the_same_reservation(self):
        site = self.browser_site(self.root, True)
        url = site + '/api/v1/profiles/default/train/dispatch'
        headers = {'Origin': site.removesuffix(runtime.MOUNT), 'Cookie': 'operator=fixture',
                   'Sec-Fetch-Site': 'same-origin', 'X-Evolis-CSRF': self.server.run_action_token}
        database = Database.for_profile(self.root)
        fleet = Fleet(QueueStorage(database, 'develop'))
        run_id, pack_id = 'a' * 32, 'b' * 32
        car = Car('release-20261209000000-aaa', 'a' * 40, fixed_tag='0.3.32.20261209000000.aaa')
        fleet.add(0, RunNode(run_id, car, status='completed'))
        index = DispatchIndex(database)
        manifest = {'pack_id': pack_id, 'queue_revision': 1, 'target': 'develop', 'base_sha': 'b' * 40,
                    'head_sha': 'c' * 40, 'tree_sha': 'd' * 40, 'version': '0.3.33', 'ejected': [],
                    'sources': [{'run_id': run_id, 'head_sha': car.head, 'branch': car.branch, 'tag': car.fixed_tag}]}
        install(self.root)
        index.record_pack(pack_id, prepared(self.root, manifest))
        with patch('evolis.workflows.merge_train.dispatch.check_dispatch_live') as live:
            status, receipt = runtime.post_json(url, {'revision': 1, 'pack_id': pack_id}, headers)
            assert status == 200 and receipt['head_sha'] == manifest['head_sha']
            assert receipt['status'] == 'pending_promotion'
            assert receipt['preparation'] == 'assembled_pending_verification'
            assert self.cli('dispatch', '--revision', '1', pack_id) == (0, receipt)
            assert runtime.post_json(url, {'revision': 1, 'pack_id': 'c' * 32}, headers)[0] == 409
            live.assert_called_once()
        saved = index.current('develop')
        assert saved and saved['pack_id'] == pack_id and 'promotion_run_id' not in saved
        pause = site + '/api/v1/profiles/default/train/pause'
        assert runtime.post_json(pause, {'revision': 1, 'action': 'pause', 'reason': 'hold'}, headers)[0] == 200
        assert runtime.post_json(url, {'revision': 1, 'pack_id': pack_id}, headers)[0] == 409
        assert self.cli('dispatch', '--revision', '1', pack_id)[0] == 1
        assert self.cli('resume', '--revision', '2')[0] == 0
        assert runtime.post_json(url, {'revision': 1, 'pack_id': pack_id}, headers)[0] == 409
        assert index.current('develop') == saved
        release = site + '/api/v1/profiles/default/train/release'
        payload = {'revision': 3, 'pack_id': pack_id, 'confirm': 'release-unbound'}
        assert runtime.post_json(release, payload, headers | {'X-Evolis-CSRF': ''})[0] == 403
        assert runtime.post_json(release, payload | {'revision': 0}, headers)[0] == 409
        assert self.cli('release', '--revision', '0', pack_id, '--confirm', 'release-unbound')[0] == 1
        status, released = runtime.post_json(release, payload, headers)
        assert status == 200 and released == {'target': 'develop', 'revision': 4,
                                             'pack_id': pack_id, 'status': 'released'}
        assert index.current('develop') is None
        assert self.cli('queue')[1]['revision'] == 4
