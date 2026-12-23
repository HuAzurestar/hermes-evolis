"""G5 production roots. No synthetic replacement registry on any happy path."""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import test_daemon_cli_mcp as daemon
import test_dashboard_api_runtime as runtime
import test_dashboard_discovery as dashboard
import test_guides as guides

from evolis.core.assets import asset_install
from evolis.core.config.profile import OWNER, OWNER_FILE
from evolis.core.session_binding import SessionBinding
from evolis.core.workflow import WorkflowLoadError, load_workflow
from evolis.surfaces.cli import cli

from .g5_cases import FLOWS, copy_bundle


def without(registry, kind, ref):
    providers = dict(getattr(registry, kind))
    del providers[ref]
    return replace(registry, **{kind: providers})


class BundleTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        copy_bundle(self.root)

    def test_each_declared_provider_is_required(self):
        registry = asset_install.CAPABILITIES
        self.assertTrue(set(FLOWS) <= {p.stem for p in (self.root / 'workflow').glob('*.yaml')})
        for flow in FLOWS:
            options = {'paper_landing': flow == 'math-paper'}
            definition = load_workflow(self.root, flow, registry, **options)
            for kind in ('tools', 'acceptance'):
                refs = {ref for node in definition.tasks for ref in getattr(node.task, kind)}
                if kind == 'acceptance':
                    refs.update(ref for node in definition.tasks for _, rule in node.task.checkout
                                for ref in rule.methods)
                self.assertTrue(refs)
                for ref in sorted(refs):
                    with self.subTest(flow=flow, kind=kind, ref=ref):
                        missing = without(registry, kind, ref)
                        with self.assertRaises(WorkflowLoadError) as error:
                            load_workflow(self.root, flow, missing, **options)
                        self.assertIs(type(error.exception), WorkflowLoadError)
                        self.assertIn(f'{ref} 未注册', str(error.exception))

    def preview(self, flow):
        stdout, stderr = StringIO(), StringIO()
        with (patch.object(cli, '_hermes_launcher', return_value=([], Path(sys.executable))),
              patch('evolis.lifecycle.resolve_root', return_value=self.root),
              redirect_stdout(stdout), redirect_stderr(stderr)):
            status = cli.main(['install', '--profile', 'fixture', '--preview-asset', flow])
        return status, stdout.getvalue(), stderr.getvalue()

    def test_cli_preview(self):
        for flow in FLOWS:
            with self.subTest(flow=flow):
                status, text, error = self.preview(flow)
                self.assertEqual(status, 0, error)
                self.assertIn(f'workflow {flow} (bundled', text)
                ref = 'evolis_prepare_promote' if flow == 'evolis-release-promote' else 'evolis_multica_issue_bind'
                missing = without(asset_install.CAPABILITIES, 'tools', ref)
                with patch.object(asset_install, 'CAPABILITIES', missing):
                    status, text, error = self.preview(flow)
                self.assertEqual((status, text), (1, ''))
                self.assertIn(f'{ref} 未注册', error)
        self.assertFalse((self.root / 'profiles').exists())


class FastAPIAssembly(dashboard.DashboardHTTPCase):
    def setUp(self):
        with patch.dict(os.environ, EVOLIS_DASHBOARD_ACTION_ORIGIN='http://127.0.0.1:12345',
                        EVOLIS_DASHBOARD_OPERATOR_PROXY_TOKEN=runtime.PROXY_TOKEN,
                        EVOLIS_DASHBOARD_OPERATOR_BASE_PATH=runtime.MOUNT):
            super().setUp()
        (self.root / 'profiles/evolis' / OWNER_FILE).write_bytes(OWNER)

    def test_read_only_upgrade_plans(self):
        for flow in FLOWS:
            with self.subTest(flow=flow):
                path = f'/api/v1/profiles/evolis/assets/workflow/{flow}/upgrade'
                status, _, body = self.get(path)
                self.assertEqual((status, json.loads(body)['code']), (403, 'forbidden'))
                code, _, data = self.get(path, {'X-Evolis-Operator-Proxy': runtime.PROXY_TOKEN})
                self.assertEqual(code, 200, data)
                changes = json.loads(data)['changes']
                self.assertEqual([c['name'] for c in changes if c['kind'] == 'workflow'], [flow])
                ref = 'evolis_prepare_promote' if flow == 'evolis-release-promote' else 'evolis_multica_issue_bind'
                missing = without(asset_install.CAPABILITIES, 'tools', ref)
                with patch.object(asset_install, 'CAPABILITIES', missing):
                    denied, _, body = self.get(path, {'X-Evolis-Operator-Proxy': runtime.PROXY_TOKEN})
                self.assertEqual((denied, json.loads(body)['code']), (400, 'bad_request'))
                self.assertFalse((self.root / 'profiles/evolis/workflow' / f'{flow}.yaml').exists())


class HermesAssembly(unittest.TestCase):
    def test_registered_shim_passes_complete_runtime_capabilities(self):
        # Use the real host registration and handler. Capture the actual registry
        # rather than constructing one from the same constants as the plugin.
        host = guides.GuideTests()
        self.addCleanup(host.doCleanups)
        adapter = guides.Host()
        adapter.subagent_lifecycle = guides.Lifecycle()
        with patch.object(guides, 'Host', return_value=adapter):
            host.setUp()
        copy_bundle(host.root)
        original = SessionBinding.run
        with patch.object(SessionBinding, 'run', autospec=True, side_effect=original) as calls:
            view = host.call('evolis_run', workflow_name='demo')
        self.assertEqual(view['state'], 'P')
        calls.assert_called_once()
        registry = calls.call_args.args[3]
        for flow, (first, _) in FLOWS.items():
            with self.subTest(flow=flow):
                loaded = load_workflow(host.root, flow, registry, paper_landing=flow == 'math-paper')
                self.assertEqual(loaded.tasks[0].id, first)
                ref = loaded.tasks[0].task.acceptance[0]
                with self.assertRaises(WorkflowLoadError) as error:
                    load_workflow(host.root, flow, without(registry, 'acceptance', ref))
                self.assertIn(f'{ref} 未注册', str(error.exception))


@unittest.skipUnless(sys.platform in {'linux', 'darwin'}, 'Unix daemon')
class DaemonAssembly(unittest.TestCase):
    def test_unauthenticated_rpc_cannot_dispatch_workflow_tools(self):
        # Catalog parity is not an execution grant. Reject every unbound write.
        process = daemon.DaemonProcessTests()
        self.addCleanup(process.doCleanups)
        process.setUp()
        process._expect_state('start', 'running')
        names = ('evolis_run', 'evolis_task_tool', 'evolis_checkout')
        _, catalog, *denials = process._mcp(
            daemon._initialize(), daemon._message('notifications/initialized'), daemon._message('tools/list', 1),
            *(daemon._message('tools/call', i, name=name, arguments={}) for i, name in enumerate(names, 2)),
        )
        self.assertCountEqual([s['name'] for s in catalog['result']['tools']],
                              ['evolis_daemon_status', *daemon._REGISTERED])
        self.assertEqual([(r['id'], r['error']['code']) for r in denials], [(2, -32004), (3, -32004), (4, -32004)])
