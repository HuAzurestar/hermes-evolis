"""Exercise the real Profile worker; only the native host itself is a fixture."""

import importlib.util
import json
import os
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import test_await_tool as child
from test_await_tool import Lifecycle
from test_guides import Host

import evolis._plugin as plugin
from evolis.adapters.hermes.await_tool import AwaitTool
from evolis.adapters.hermes.lifecycle_payload import FILES, payload_bytes
from evolis.adapters.hermes.trajectory_hermes import HOOKS
from evolis.adapters.hermes.wake_state import WakeLease, deliver_to_host
from evolis.contracts.rpc import CallContext, Context, ProtocolError, ToolProxyParams
from evolis.core.run_events import read_observations
from evolis.core.run_store import RunStore
from evolis.gateway.daemon_receipts import IngressFence

if sys.platform in ('darwin', 'linux'):
    from evolis.adapters.hermes.shim import HermesShim
    from evolis.gateway.host_channel import HostPeer
    from evolis.gateway.native_host import NativeHost
    from evolis.surfaces.daemon.client import LocalRPCClient
    from evolis.surfaces.daemon.lifecycle import daemon_sample, socket_path, start_daemon, stop_daemon


def equal(actual, expected):
    if actual != expected:
        raise AssertionError(f'{actual!r} != {expected!r}')


class _Host(Host):
    def __init__(self):
        super().__init__()
        self.schemas = {}
        self._manager = SimpleNamespace(has_gateway_message_injector=True)
        self.lifecycle = Lifecycle()
        self.subagent_lifecycle = self.lifecycle
        self.unload = []

    def register_tool(self, *, name, handler, **kwargs):
        super().register_tool(name=name, handler=handler)
        self.schemas[name] = kwargs['schema']

    def on_unload(self, close):
        self.unload.append(close)

    def _gateway_injection_allowed(self):
        return True


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.case = child.AwaitTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.host, self.binding, self.await_tool = self.case.host, self.case.binding, self.case.await_tool
        self.main, self.run_id, self.read = self.case.main, self.case.run_id, self.case.read

    def test_recovered_host_result_preserves_binding_and_finishes_once(self):
        self.await_tool.wake_available = lambda: True
        self.await_tool.call(self.main, 'A', 'resume-op', 'inspect', turn_id='original')
        waiting = self.read()
        self.host.mode = 'ready'
        recovered = AwaitTool(self.binding, self.host, wake_available=lambda: True)

        def observe(binding, handle):
            if binding != waiting['control']['binding']:
                self.fail('Result was requested on the wrong route')
            return self.host.result(handle)

        recovered.recover_child(waiting, observe)
        recovered.recover_child(waiting, observe)
        finished = self.read()
        rows = [row for row in finished['decisions'] if row.get('status') == 'finished']
        if (self.host.launches, finished['task_states']['A'], len(rows)) != (1, 'R', 1):
            self.fail('Lost or duplicated an operation across restart')
        if not rows[0].get('delivery_id') or rows[0]['origin_turn_id'] != 'original':
            self.fail('Recovery lost the original delivery scope')

    def test_recovery_never_reads_a_stopped_or_rebound_handle(self):
        self.await_tool.wake_available = lambda: True
        self.await_tool.call(self.main, 'A', 'resume-op', 'inspect', turn_id='original')
        self.binding.store.set_execution(self.run_id, allowed=False)
        self.await_tool.recover_child(self.read(), lambda *_: self.fail('Read after stop'))
        self.binding.store.set_execution(self.run_id, allowed=True)
        self.await_tool.recover_child(self.read(), lambda *_: self.fail('Read a revoked handle'))


class FenceTests(unittest.TestCase):
    def test_uncertain_write_survives_restart_with_no_contents(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            state = root / 'evolis' / 'daemon'
            state.mkdir(parents=True)
            identity = ('wake', 'private-delivery-marker')
            fence = IngressFence(root)
            with ThreadPoolExecutor(max_workers=4) as pool:
                equal(sum(pool.map(fence.reserve, [identity] * 4)), 1)
            equal(IngressFence(root).reserve(identity), False)
            equal(b'private-delivery-marker' in fence.path.read_bytes(), False)
            fence.refused(identity)
            equal(fence.reserve(identity), True)


@unittest.skipUnless(sys.platform in ('linux', 'darwin'), 'real Unix IPC')
class DaemonBusinessTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix='db-')
        self.addCleanup(temp.cleanup)
        root = self.root = Path(temp.name).resolve()
        (root / 'workflow').mkdir()
        (root / 'task').mkdir()
        (root / 'workflow/demo.yaml').write_text(
            'schema: evolis.workflow/v1\nid: demo\ntasks:\n  - {id: A, uses: a, rely: []}\n'
            '  - {id: B, uses: b, rely: [A]}\n', encoding='utf-8')
        for task, tools in (('a', '[{ref: evolis_await_tool}]'), ('b', '[]')):
            (root / f'task/{task}.yaml').write_text(
                f'title: Task {task}\nguide: work with {task}\ntools: {tools}\nacceptance: []\n', encoding='utf-8')
        self.store = RunStore(root)
        self.turn = 'turn-1'
        self.call_id = 'call-1'
        self.host = _Host()
        self.addCleanup(stop_daemon, root)
        self.addCleanup(self.disconnect)
        self.client = LocalRPCClient(socket_path(root), timeout=5)

    def disconnect(self):
        while self.host.unload:
            self.host.unload.pop()()

    def connect(self):
        equal(start_daemon(self.root), 'running')
        sample = daemon_sample(self.root)
        if not sample.pid or sample.pid == os.getpid():
            self.fail('No separate daemon process')
        self.host = _Host()
        self.link = NativeHost(self.root, self.host, (
            lambda sid, _root: (sid, 'route'), lambda: {'turn_id': self.turn, 'call_id': self.call_id},
            lambda _history: None, plugin._restore_request, deliver_to_host), HermesShim, HostPeer)
        self.link.register(managed=False)

    def call(self, name, *, original=None, **args):
        self.call_id = original or uuid4().hex
        return json.loads(self.host.tools[name](args, session_id='main'))

    def hook(self, name, **data):
        handler, = self.host.hooks[name]
        return handler(session_id='main', turn_id=self.turn, **data)

    def create(self):
        self.connect()
        created = self.call('evolis_run', workflow_name='demo')
        equal(created.get('error'), None)
        equal(created['state'], 'P')
        return created['run_id']

    def denied(self, params):
        try:
            self.client.call_tool(params)
        except ProtocolError as exc:
            equal(exc.code, -32004)
        else:
            self.fail('Unauthenticated command accepted')

    def test_exact_catalog_and_untrusted_peers(self):
        self.connect()
        local = _Host()
        with patch.dict(sys.modules, {'hermes_constants': SimpleNamespace(get_hermes_home=lambda: self.root)}), (
                patch.object(local, 'on_unload', None)):
            plugin.register(local)
        catalog = self.client.list_tools(Context(session_id='main', turn_id='test')).tools
        equal(catalog[0].name, 'evolis_daemon_status')
        equal({t.name: {'name': t.name, 'description': t.description, 'parameters': t.input_schema}
               for t in catalog[1:]}, local.schemas)
        equal(self.host.schemas, local.schemas)
        equal(set(self.host.hooks), set(HOOKS) | set(local.hooks))
        context = CallContext(session_id='main', turn_id='test', call_id='call')
        params = ToolProxyParams(context=context, name='evolis_run', arguments={'workflow_name': 'demo'})
        self.denied(params)
        context.route, context.capability = 'route', 'not-a-capability'
        self.denied(ToolProxyParams(context=context, name=params.name, arguments=params.arguments))
        equal(list(self.store.list_runs()), [])

    def test_real_host_claim_guide_continuation_once_and_restart(self):
        run = self.create()
        with WakeLease(self.root).tick() as held:
            equal(held, False)
        self.hook('pre_tool_call', tool_name='evolis_checkout', tool_call_id='claim')
        claim = self.call('evolis_checkout', original='claim', action='claim', task_name='A')
        equal(claim['accepted'], True)
        self.hook('post_tool_call', tool_name='evolis_checkout', tool_call_id='claim', status='ok')
        before = self.store.read(run)
        equal(before['task_states']['A'], 'R')
        equal(before['control']['binding']['session_id'], 'main')
        equal('error' in self.call('evolis_checkout', original='claim', action='success', task_name='A'), True)
        equal(self.store.read(run), before)
        self.hook('post_llm_call')
        self.hook('post_llm_call')
        equal(len(self.host.sent), 1)
        token, route = self.host.sent[0]
        equal(route, 'route')
        self.turn = 'turn-2'
        decision = self.hook('pre_llm_call', user_message=token)
        equal('Evolis accepted continuation' in decision['context'], True)
        equal(self.hook('pre_llm_call', user_message=token)['action'], 'block')
        events = read_observations(self.store, self.store.read(run))
        equal(sum(event['kind'] == 'delivery_consumed' for event in events), 1)
        equal({event['hook'] for event in events if event['kind'] == 'hook'}, set(plugin.HOOKS))
        self.disconnect()
        stop_daemon(self.root)
        self.connect()
        equal(self.call('evolis_list', instance='workflow_run')['runs'][0]['run_id'], run)
        equal(self.store.read(run)['control']['claims'], before['control']['claims'])
        self.turn = 'turn-1'
        equal('error' in self.call('evolis_checkout', original='claim', action='success', task_name='A'), True)
        equal(self.store.read(run)['task_states']['A'], 'R')

    def test_q_survives_restart_no_relaunch(self):
        run = self.create()
        equal(self.call('evolis_checkout', action='claim', task_name='A')['accepted'], True)
        waiting = self.call('evolis_await_tool', task_name='A', operation_id='only', goal='review')
        equal(waiting.get('status'), 'waiting')
        equal(self.host.lifecycle.launches, 1)
        equal(self.store.read(run)['task_states']['A'], 'Q')
        self.disconnect()
        stop_daemon(self.root)
        self.connect()
        self.turn = 'after'
        self.host.lifecycle.mode = 'ready'
        finished = self.call('evolis_await_tool', task_name='A', operation_id='only')
        equal(finished.get('status'), 'finished')
        equal(self.host.lifecycle.launches, 0)
        equal(self.store.read(run)['task_states']['A'], 'R')

    def test_invalid_configuration_is_diagnostic_only_until_repaired(self):
        config = self.root / 'evolis.yaml'
        config.write_text('dashboard: [broken]\n', encoding='utf-8')
        equal(start_daemon(self.root), 'running')
        context = Context(session_id='main', turn_id='test')
        equal([t.name for t in self.client.list_tools(context).tools], ['evolis_daemon_status'])
        pid = daemon_sample(self.root).pid
        config.unlink()
        deadline = monotonic() + 10
        while len(self.client.list_tools(context).tools) == 1:
            if monotonic() >= deadline:
                self.fail('Worker did not recover after valid configuration was restored')
            sleep(.1)
        self.create()
        equal(daemon_sample(self.root).pid, pid)

    def test_old_owner_prevents_business_and_parallel_sends(self):
        with WakeLease(self.root).tick(resident=True) as held:
            equal(held, True)
            equal(start_daemon(self.root), 'running')
            with WakeLease(self.root).tick() as contender:
                equal(contender, False)
            equal(list(self.store.list_runs()), [])
            stop_daemon(self.root)
        self.create()
        equal(len(list(self.store.list_runs())), 1)

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS plugin entry')
    def test_plugin_registration_reaches_resident_worker(self):
        target = self.root / 'plugins' / 'evolis'
        for name in FILES:
            path = target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload_bytes(name))
        spec = importlib.util.spec_from_file_location('isolated_evolis_plugin', target / '__init__.py')
        if not spec or not spec.loader:
            self.fail('Installed plugin missing')
        installed = importlib.util.module_from_spec(spec)
        equal(daemon_sample(self.root).state, 'stopped')
        with patch.dict(sys.modules, {spec.name: installed}):
            spec.loader.exec_module(installed)
            self.exercise_installed(installed)
        equal(daemon_sample(self.root).state, 'running')
        with WakeLease(self.root).tick() as held:
            equal(held, False)

    def exercise_installed(self, installed):
        with patch.dict(sys.modules, {'hermes_constants': SimpleNamespace(get_hermes_home=lambda: self.root)}), (
                patch.object(installed, '_host_caller', return_value=('main', 'route'))), (
                patch.object(installed, '_host_call_ids', return_value={'turn_id': 'turn', 'call_id': 'create'})):
            installed.register(self.host)
            equal(self.call('evolis_run', workflow_name='demo')['state'], 'P')
        equal(len(self.host.hooks['pre_llm_call']), 1)
        equal(len(list(self.store.list_runs())), 1)
