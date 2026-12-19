"""Plugin startup in an isolated Profile with synthetic staging authorities only."""

import sys
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import test_train_staging_owner as fixture
from test_guides import Host

from evolis import _plugin as plugin
from evolis.connectors.git.workspace import WorkspaceError
from evolis.train import staging, trigger

__all__: list[str] = []


class Context(Host):
    evolis_pack_hosts: object = None

    def on_unload(self, _callback):
        return None


class BindingTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        case = fixture.OwnerTests('test_exact_scope_and_generation')
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.fx = case.fx
        self.auth = case.auth
        self.pack = staging.PhaseHost(self.root, 'pack', self.auth.connect(), send=True)

    def startup(self, rows):
        ctx = Context()
        ctx.evolis_pack_hosts = rows
        constants = SimpleNamespace(get_hermes_home=lambda: self.root)
        with (patch.dict(sys.modules, hermes_constants=constants),
              patch.object(plugin, 'start_background_services') as start):
            plugin.register(ctx)
        start.assert_called_once()
        wake = start.call_args.args[2]
        self.addCleanup(wake.close)
        wake.available = lambda: True
        wake.clock = self.fx.host.clock
        return wake

    def begin(self, wake, root):
        return trigger.begin(self.fx.snapshot, self.fx.plan, self.fx.authorize, wake, profile_root=root)

    def denied(self, wake, root):
        try:
            self.begin(wake, root)
        except WorkspaceError as error:
            if str(error) != 'pack_dispatch_not_authorized':
                raise
        else:
            self.fail('Untrusted host could send')
        if self.fx.posts or self.fx.snapshot['decisions']:
            self.fail('Denied send reserved or dispatched')

    def test_startup_rejects_ambiguous_untrusted_and_foreign_sources(self):
        row = self.pack
        for rows in (None, (), [row], (self.fx.port,), (row.source,), (row, row),
                     (row, replace(row, phase='baseline')), (replace(row, phase='other'),),
                     (replace(row, profile_root=self.root.parent),), (dict(phase='pack', send=True),)):
            wake = self.startup(rows)
            if any(port is not None for port in (wake.pack_dispatch, wake.pack_baseline, wake.pack_subset)):
                self.fail('Expected all ports closed')
            self.denied(wake, self.root)
        self.auth.owners.assert_not_called()

    def test_phase_separation_profile_drift_and_no_raw_fallback(self):
        base = staging.PhaseHost(self.root, 'baseline', self.auth.connect())
        sub = staging.PhaseHost(self.root, 'subset', self.auth.connect())
        wake = self.startup((sub, self.pack, base))
        if wake.pack_dispatch is not self.pack or wake.pack_baseline is not base or wake.pack_subset is not sub:
            self.fail('Supervisor did not bind all three phases')
        self.denied(wake, self.root.parent)
        with patch.object(wake.binding, 'profile_root', self.root.parent):
            self.denied(wake, self.root)
        for wrong in (self.fx.port, self.pack.source, base, sub, None):
            with patch.object(wake, 'pack_dispatch', wrong):
                self.denied(wake, self.root)
        self.auth.owners.assert_not_called()
        self.begin(wake, self.root)
        if len(self.fx.posts) != 1:
            self.fail('Expected one authorized send')

    def test_read_only_startup_reconciles_but_never_creates_a_new_intent(self):
        read_only = staging.PhaseHost(self.root, 'pack', self.pack.source)
        self.denied(self.startup((read_only,)), self.root)
        self.auth.grants.assert_not_called()
        sender = self.startup((self.pack,))
        first = self.begin(sender, self.root)
        sender.close()
        self.auth.attest(self.fx.snapshot['decisions'][0]['pack_scope'], self.fx.response)
        self.auth.grants.side_effect = AssertionError('Reauthorization during recovery')
        self.auth.principal.side_effect = AssertionError('Sender required during recovery')
        reader = self.startup((read_only,))
        if self.begin(reader, self.root) != first or len(self.fx.posts) != 1:
            self.fail('Reconciliation changed the provider identity or resent')
        self.auth.receipts.assert_called_once_with(self.fx.key)
