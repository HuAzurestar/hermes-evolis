"""Exercise the actual relocated payload across an in-place Profile upgrade."""

import contextlib
import importlib
import importlib.util
import io
import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch

from evolis.adapters.hermes.lifecycle import Installation, lifecycle
from evolis.adapters.hermes.wake_lease import lease_status
from evolis.adapters.hermes.wake_state import LEASE_SECONDS, WakeLease


class WakeVersionTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = WakeLease(self.root).path
        self.path.parent.mkdir()

    def status(self):
        return lease_status(self.root, LEASE_SECONDS)

    def test_unavailable_or_stale_is_not_a_live_version_mismatch(self):
        if self.status()['live'] or self.path.exists():
            self.fail('Missing lease must remain absent')
        for data in (b'{', b'{}', b'[]', b' ' * 2048, b'{"pid":2,"heartbeat":NaN}',
                     b'{"pid":2,"heartbeat":true}', b'{"pid":2,"heartbeat":1e900}'):
            self.path.write_bytes(data)
            if self.status() != dict(live=False, reason='heartbeat_unavailable'):
                self.fail('Malformed lease was trusted')
        for offset in (-LEASE_SECONDS, LEASE_SECONDS):
            self.path.write_text(json.dumps(dict(pid=1, heartbeat=monotonic() + offset)), encoding='ascii')
            if self.status()['live'] or 'warning' in self.status():
                self.fail('A stale or future heartbeat raised a live warning')

    def test_symlinks_and_untrusted_version_strings_are_not_rendered(self):
        source = self.root / 'untrusted'
        source.write_text(json.dumps(dict(pid=1, heartbeat=monotonic(), running_plugin_version='secret-canary')),
                          encoding='ascii')
        self.path.symlink_to(source)
        if self.status()['live']:
            self.fail('Followed a redirected lease')
        self.path.unlink()
        self.path.write_bytes(source.read_bytes())
        receipt = self.root / 'plugins/evolis/.evolis-version.json'
        receipt.parent.mkdir(parents=True)
        receipt.symlink_to(source)
        status = self.status()
        if status['warning'] != 'plugin_version_unverified' or 'canary' in str(status):
            self.fail('Untrusted metadata was rendered')

    def load(self, plugin, alias):
        spec = importlib.util.spec_from_file_location(alias, plugin / '__init__.py')
        if not spec or not spec.loader:
            self.fail('No relocated payload loader')
        module = importlib.util.module_from_spec(spec)
        sys.modules[alias] = module
        spec.loader.exec_module(module)
        return importlib.import_module(alias + '.adapters.hermes.wake_state')

    def install(self, target):
        if lifecycle('install', target) != 0:
            self.fail('Isolated installation failed')

    def tick(self, lease, **kwargs):
        with lease.tick(**kwargs) as held:
            if not held:
                self.fail('Expected the designated owner to acquire the lease')

    def check_owner(self, version):
        status = self.status()
        if not status['live'] or status['running_plugin_version'] != version or 'warning' in status:
            self.fail(f'Incorrect owner status: {status}')

    @unittest.skipUnless(os.name == 'posix', 'requires POSIX wake locks')
    def test_process_version_survives_upgrade_until_restart_and_is_not_lent_to_peer(self):
        target = Installation(self.root, Path(sys.executable), running_version='0.3.57')
        target.home.mkdir(parents=True)
        target.mark_profile()
        target.config.write_text('{}\n', encoding='utf-8')
        self.root = target.home
        self.path = WakeLease(self.root).path
        with patch.dict(sys.modules), contextlib.redirect_stdout(io.StringIO()):
            self.install(target)
            old = self.load(target.plugin, 'old_wake_probe')
            lease = old.WakeLease(self.root)
            self.tick(lease)
            self.check_owner('0.3.57')
            new = '0.3.57.post20261219090000+gabc'
            target.running_version = new
            self.install(target)
            before = self.path.read_bytes()
            if self.status()['warning'] != 'plugin_version_mismatch' or self.path.read_bytes() != before:
                self.fail('Read-only check missed the upgrade between ticks or modified the lease')
            with self.assertLogs(old.LOG, 'WARNING') as logs:
                self.tick(lease)
                self.tick(lease)
            if len(logs.output) != 1 or 'restart the host Gateway' not in logs.output[0]:
                self.fail('Missing or repeated Gateway warning')
            state = json.loads(self.path.read_bytes())
            if (state['running_plugin_version'], state['installed_plugin_version']) != ('0.3.57', new):
                self.fail('Heartbeat replaced loaded version with installed version')
            peer = self.load(target.plugin, 'new_wake_probe').WakeLease(self.root)
            self.tick(lease, handoff=lambda: (peer.owner, os.getpid()))
            if not self.status()['handoff']:
                self.fail('Expected an unconfirmed peer grant')
            self.check_owner(None)
            self.tick(peer)
            self.check_owner(new)
