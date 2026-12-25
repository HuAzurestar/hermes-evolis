"""Disposable daemon recorder process and real Gateway/System HTTP reads."""

import multiprocessing
import os
import sqlite3
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import test_dashboard_discovery as discovery

from evolis.contracts.dashboard import SystemPanel
from evolis.contracts.dashboard_gateway import GatewayDetail, GatewayPage
from evolis.gateway.daemon_history import DaemonHistory, Ingress, live_ingress
from evolis.gateway.history import get_operation, list_operations
from evolis.surfaces.dashboard.dashboard import DashboardServer
from evolis.surfaces.dashboard_api import read_system

if sys.platform in {'linux', 'darwin'}:
    from evolis.contracts.rpc import CallContext, ToolProxyParams
    from evolis.surfaces.daemon.client import LocalRPCClient
    from evolis.surfaces.daemon.lifecycle import socket_path, start_daemon, stop_daemon

_BASE = '/api/v1/profiles/default'
_HISTORY = _BASE + '/gateway/operations'
_PRIVATE = 'private-marker-not-a-name'
_RUN = 'ab' * 16


def _equal(actual, expected):
    if actual != expected:
        raise AssertionError(f'{actual!r} != {expected!r}')


def _worker(root, link):
    journal = DaemonHistory(root)
    journal.start(True)
    for method, name in [('handshake', ''), ('tool.list', ''), ('tool.proxy', 'evolis_daemon_status'),
                         ('tool.proxy', 'evolis_' + _PRIVATE), ('hook.event', _PRIVATE), ('host.forward', 'catalog')]:
        journal.finish(journal.begin(method, name, None), 'success')
    link.send('ready')
    _equal(link.recv(), 'begin')
    token = journal.begin('tool.proxy', 'evolis_list', _RUN)
    link.send(token)
    _equal(link.recv(), 'finish')
    journal.finish(token, 'success')
    journal.finish(token, 'error')
    journal.begin('hook.event', 'pre_tool_call', _PRIVATE)
    os._exit(17)  # Hard stop after commit, deliberately bypassing close().


class DaemonIngressHTTPTests(discovery.DashboardHTTPCase):
    def setUp(self):
        self.root = Path(self.enter_tempdir()).resolve()
        other = self.root / 'profiles' / 'other'
        other.mkdir(parents=True)
        (other / 'config.yaml').write_text('{}')
        self.server = self.start(DashboardServer(0, data_root=self.root))

    def panel(self, state, pid, profile='default'):
        # Substitute only the authenticated lifecycle observation, never the journal.
        sample = SimpleNamespace(state=state, pid=pid, version='0.4.0' if state == 'running' else None)
        with patch.object(read_system, 'import_module') as lifecycle:
            lifecycle.return_value.daemon_sample.return_value = sample
            status, headers, raw = self.get(f'/api/v1/profiles/{profile}/system')
        _equal(status, 200)
        panel = SystemPanel.model_validate_json(raw, strict=True)
        _equal(panel.hook_events_buffered, 0)
        _equal(panel.model_dump()['daemon'], {'state': state, 'version': sample.version})
        _equal(str(self.root).encode() in raw, False)
        return headers.get('X-Evolis-Daemon-Owner'), headers.get('X-Evolis-Daemon-Ingress')

    def page(self):
        status, _, raw = self.get(_HISTORY + '?endpoint=gateway')
        _equal(status, 200)
        _equal(_PRIVATE.encode() in raw, False)
        return GatewayPage.model_validate_json(raw, strict=True).items

    @unittest.skipUnless(sys.platform in {'linux', 'darwin'}, 'Unix worker')
    def test_production_worker_and_dashboard_share_only_committed_receipts(self):
        self.addCleanup(stop_daemon, self.root)
        _equal(start_daemon(self.root), 'running')
        rpc = LocalRPCClient(socket_path(self.root), timeout=5)
        context = CallContext(session_id=_PRIVATE, turn_id='turn', call_id='call')
        rpc.probe()
        result = rpc.call_tool(ToolProxyParams(context=context, name='evolis_list',
                                               arguments={'instance': 'workflow_run'}))
        _equal(result.output, {'runs': []})
        status, headers, raw = self.get(_BASE + '/system')
        _equal(status, 200)
        _equal(SystemPanel.model_validate_json(raw, strict=True).model_dump()['daemon']['state'], 'running')
        _equal(headers.get('X-Evolis-Daemon-Owner'), 'true')
        _equal(headers.get('X-Evolis-Daemon-Ingress'), '1')
        item, = self.page()
        _equal((item.purpose, item.status), ('tool.proxy · evolis_list', 'RPC 处理成功'))
        stop_daemon(self.root)
        _, headers, raw = self.get(_BASE + '/system')
        _equal(SystemPanel.model_validate_json(raw, strict=True).model_dump()['daemon']['state'], 'stopped')
        _equal(headers.get('X-Evolis-Daemon-Owner'), None)
        _equal(self.page(), [item])

    def test_current_worker_only_probes_crash_and_restart(self):
        ctx = multiprocessing.get_context('spawn')
        parent, child = ctx.Pipe()
        with parent, child:
            proc = ctx.Process(target=_worker, args=(self.root, child))
            proc.start()
            try:
                _equal(parent.poll(15), True)
                _equal(parent.recv(), 'ready')
                _equal(self.panel('running', proc.pid), ('true', '0'))
                _equal(self.page(), [])
                parent.send('begin')
                _equal(parent.poll(15), True)
                token = parent.recv()
                self.check_live(proc.pid, token)
                parent.send('finish')
                proc.join(15)
                _equal(proc.exitcode, 17)
            finally:
                if proc.is_alive():
                    proc.kill()
                    proc.join(5)
        _equal(self.panel('stopped', None), (None, None))
        _equal(self.panel('unavailable', None), (None, None))
        _equal(self.panel('running', os.getpid()), (None, None))
        replacement = DaemonHistory(self.root)
        replacement.start(False)
        _equal(self.panel('running', os.getpid()), ('false', '0'))
        replacement.finish(replacement.begin('tool.proxy', 'evolis_run', None), 'denied')
        _equal(self.panel('running', os.getpid()), ('false', '1'))
        replacement.close()
        _equal(self.panel('running', os.getpid()), (None, None))
        items = {item.purpose: (item.status, item.step_count, item.run_id) for item in self.page()}
        _equal(items, {
            'tool.proxy · evolis_list': ('RPC 处理成功', 2, _RUN),
            'hook.event · pre_tool_call': ('已接收 · 结果未知', 1, None),
            'tool.proxy · evolis_run': ('已拒绝', 2, None),
        })
        _equal(_PRIVATE.encode() in replacement.path.read_bytes(), False)

    def check_live(self, pid, token):
        _equal(self.panel('running', pid), ('true', '1'))
        _equal(self.panel('running', pid, 'other'), (None, None))
        _equal(self.panel('running', None), (None, None))
        (op,) = self.page()
        _equal((op.source, op.transport, op.run_id), ('daemon.rpc', 'Unix RPC', _RUN))
        path = _HISTORY + '/' + op.operation_id
        status, _, raw = self.get(path)
        _equal(status, 200)
        _equal(token.encode() in raw, False)
        detail = GatewayDetail.model_validate_json(raw, strict=True)
        _equal(op, detail.operation)
        _equal([step.receipt for step in detail.steps], ['owner'])
        _equal(self.get(path + '?endpoint=hermes')[0], 404)
        _equal(self.get(path.replace('/default/', '/other/'))[0], 404)


class DaemonHistoryTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.old = DaemonHistory(self.root)
        self.old.start(True)

    def page(self, hours=24):
        return list_operations(self.root, 'default', hours, 'gateway')

    def test_normalized_host_methods_and_forwarded_middleware(self):
        for method, name in [('hook.event', 'on_session_finalize'), ('tool.proxy', 'evolis_task_tool'),
                             ('host.forward', 'llm_request'), ('host.forward', 'open'), ('host.forward', 'close')]:
            self.old.finish(self.old.begin(method, name, None), 'success')
        _equal(self.old.begin('tool.proxy', 'pre_tool_call', None), '')
        _equal(self.old.begin('hook.event', 'evolis_list', None), '')
        _equal(live_ingress(self.root, os.getpid()), Ingress(True, 5))
        _equal(len(self.page().items), 5)

    def test_stale_recorder_fenced_and_receipts_bounded(self):
        token = self.old.begin('tool.proxy', 'evolis_checkout', None)
        second = DaemonHistory(self.root)
        second.start(False)
        self.old.finish(token, 'success')
        _equal(self.old.begin('tool.proxy', 'evolis_run', None), '')
        self.old.close()
        _equal(self.page().items[0].step_count, 1)
        with patch('evolis.gateway.daemon_history._LIMIT', 2):
            for outcome, name in [('unknown', 'post_llm_call'), ('error', 'evolis_list')]:
                second.finish(second.begin('host.forward', name, None), outcome)
        _equal(live_ingress(self.root, os.getpid()), Ingress(False, 2))
        _equal({item.status for item in self.page().items}, {'结果未知', 'RPC 处理异常'})
        second.close()

    def test_redacted_both_directions_window_and_read_only(self):
        with patch('evolis.gateway.daemon_history.time', return_value=time() - 7200):
            self.old.finish(self.old.begin('hook.event', 'pre_llm_call', _PRIVATE), _PRIVATE)
        path = self.old.path
        _equal(_PRIVATE.encode() in path.read_bytes(), False)
        _equal(self.page(1).items, [])
        (old,) = self.page().items
        detail = get_operation(self.root, 'default', 24, None, old.operation_id)
        if detail is None:
            self.fail('Expected a redacted receipt')
        _equal([step.receipt for step in detail.steps], ['owner', 'unknown'])
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('UPDATE ingress SET name=?', (_PRIVATE,))
            db.execute('UPDATE worker SET owner=?', (_PRIVATE,))
        before = self.snapshot()
        page = self.page()
        _equal((page.partial, page.items), (True, []))
        _equal(live_ingress(self.root, os.getpid()), None)
        _equal(self.snapshot(), before)

    def snapshot(self):
        return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.old.path.parent.iterdir()}

    def test_hard_link_to_other_profile_is_not_evidence(self):
        self.old.begin('tool.proxy', 'evolis_run', _RUN)
        other = self.root / 'other'
        alias = DaemonHistory(other).path
        alias.parent.mkdir(parents=True)
        alias.hardlink_to(self.old.path)
        page = list_operations(other, 'other', 24, 'gateway')
        _equal((page.partial, page.items), (True, []))
        _equal(live_ingress(other, os.getpid()), None)

    def test_redirected_store_does_not_write_or_project_another_profile(self):
        self.old.begin('tool.proxy', 'evolis_list', None)
        other = self.root / 'other'
        other.mkdir()
        (other / 'evolis').symlink_to(self.root / 'evolis')
        before = self.snapshot()
        page = list_operations(other, 'other', 24, 'gateway')
        _equal((page.partial, page.items), (True, []))
        _equal(live_ingress(other, os.getpid()), None)
        try:
            DaemonHistory(other).start(False)
        except ValueError as error:
            _equal(str(error), 'Redirected daemon history directory')
        else:
            self.fail('Redirected write was accepted')
        _equal(self.snapshot(), before)
