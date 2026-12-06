import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

from evolis.core.config.project_context import load_projects, matched_projects, pin_project_registry
from evolis.core.config.snapshot import ConfigError, ConfigStore, load_snapshot


class ConfigSnapshotTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / 'evolis.yaml'
        self.projects = self.root / 'evolis/projects.yaml'
        self.projects.parent.mkdir()

    def write(self, text):
        self.path.write_text(text, encoding='utf-8')

    def store(self, **kwargs):
        store = ConfigStore(self.root, env={}, **kwargs)
        self.addCleanup(store.close)
        return store

    def project_data(self, label='ready'):
        return {'global': {'hosts': label}, 'default_project': 'demo', 'projects': {
            'demo': {'repositories': {'app': 'example/app'}, 'match': {'label': [label]}},
        }}

    def set_projects(self, label='ready'):
        self.projects.write_text(json.dumps(self.project_data(label)), encoding='utf-8')

    def trust_repository(self):
        registry = self.root / 'evolis/repositories.json'
        registry.write_text(json.dumps({'repositories': [
            {'repository': 'Example/App', 'repo_dir': 'source', 'workspace_root': 'work'},
        ]}), encoding='utf-8')

    def test_precedence_sources_and_deep_settings_immutability(self):
        self.write('profile: separate\nhermes_python: null\ndashboard:\n  listen_port: 8001\n'
                   '  exposure_mode: tailscale_serve\n  public_origin: https://demo.tail.ts.net:8443\n'
                   '  allow_tailscale_users: [a@example.com]\n')
        snap = load_snapshot(self.root, env={'EVOLIS_DASHBOARD_LISTEN_PORT': '8002',
                                            'EVOLIS_SECRET_MASTER_KEY': 'private-sentinel'},
                             cli={'dashboard': {'allow_tailscale_users': ['b@example.com']}})
        self.assertEqual(snap.settings.dashboard.listen_port, 8002)
        self.assertEqual(snap.settings.dashboard.allow_tailscale_users, ('b@example.com',))
        self.assertEqual(snap.root, self.root)
        self.assertEqual(snap.settings.profile, 'separate')
        self.assertEqual(snap.sources['dashboard.listen_port'], 'env')
        self.assertEqual(snap.sources['dashboard.allow_tailscale_users'], 'cli')
        self.assertEqual(snap.sources['hermes_python'], 'yaml')
        self.assertEqual(snap.sources['daemon.request_timeout_ms'], 'default')
        self.assertNotIn('private-sentinel', repr(snap))
        with self.assertRaises(FrozenInstanceError):
            snap.settings.dashboard.listen_port = 9000
        with self.assertRaises(TypeError):
            snap.sources['profile'] = 'env'
        flat = load_snapshot(self.root, env={}, cli={'request_timeout_ms': 42})
        self.assertEqual(flat.sources['daemon.request_timeout_ms'], 'cli')
        self.assertEqual(flat.settings.daemon.request_timeout_ms, 42)

    def test_safe_yaml_and_redacted_errors_in_both_documents(self):
        for path in (self.path, self.projects):
            for text in (
                'profile: x\nprofile: private-sentinel\n',
                '<<: {profile: private-sentinel}\n',
                'profile: !!python/object/apply:os.system [private-sentinel]\n',
                'profile: &shared [*shared, private-sentinel]\n',
                '---\n{}\n---\nprivate-sentinel\n',
            ):
                with self.subTest(path=path.name, text=text):
                    path.write_text(text, encoding='utf-8')
                    with self.assertRaises(ConfigError) as caught:
                        load_snapshot(self.root, env={})
                    self.assertNotIn('private-sentinel', str(caught.exception))
                    self.assertTrue(caught.exception.__suppress_context__)
            path.unlink()
        with self.assertRaises(ConfigError):
            load_snapshot(self.root, env={'EVOLIS_DASHBOARD_LISTEN_PORT': 'bad'},
                          cli={'dashboard': {'listen_port': 9000}})

    def test_project_compatibility_membership_and_detached_accessors(self):
        self.set_projects()
        with self.assertRaises(ConfigError):
            load_snapshot(self.root, env={})
        self.trust_repository()
        snap = load_snapshot(self.root, env={})
        self.assertEqual(snap.project_source, Path('evolis/projects.yaml'))
        snap.projects.projects['demo'].repositories.clear()
        snap.project_registry()[1].clear()
        self.assertEqual(snap.projects.projects['demo'].repositories, {'app': 'example/app'})
        self.assertEqual(matched_projects(snap.project_registry(), {'routing_labels': ['READY']}), ('demo',))
        alternate = self.projects.with_suffix('.json')
        alternate.write_text(json.dumps(self.project_data()), encoding='utf-8')
        with self.assertRaisesRegex(ConfigError, 'Configure only one'):
            load_snapshot(self.root, env={})
        self.projects.unlink()
        self.assertEqual(load_snapshot(self.root, env={}).project_source, Path('evolis/projects.json'))
        alternate.write_text('{"projects": {}, "projects": {}}', encoding='utf-8')
        with self.assertRaises(ConfigError):
            load_snapshot(self.root, env={})

    def test_reload_is_atomic_and_pins_survive_reload(self):
        self.trust_repository()
        self.set_projects()
        store = self.store()
        old = store.pin()
        publications = []
        unsubscribe = store.subscribe(publications.append)
        self.write('daemon: {request_timeout_ms: 42}\n')
        self.projects.write_text('projects: private-sentinel', encoding='utf-8')
        self.assertIs(store.reload(), old)
        self.assertTrue(store.last_error)
        self.assertNotIn('private-sentinel', store.last_error or '')
        self.assertEqual(publications, [])
        self.set_projects('later')
        new = store.reload()
        self.assertEqual(new.generation, old.generation + 1)
        self.assertEqual(new.settings.daemon.request_timeout_ms, 42)
        self.assertEqual(old.settings.daemon.request_timeout_ms, 5000)
        self.assertIsNone(store.last_error)
        self.assertEqual(publications, [new])
        self.assertIs(store.reload(), new)
        # A legacy policy read during the operation sees the same registry as its router.
        with pin_project_registry(self.root, old.project_registry()):
            self.assertEqual(load_projects(self.root)[0]['hosts'], 'ready')
        self.assertEqual(load_projects(self.root)[0]['hosts'], 'later')
        unsubscribe()
        self.projects.unlink()
        self.path.unlink()
        self.assertEqual(store.reload().project_registry(), ({}, {}, {}))
        self.assertEqual(publications, [new])

    def test_polling_and_subscriber_failure_are_isolated(self):
        store = self.store(poll_interval=0.01)
        changed = Event()
        observed = []

        def fault(_snapshot):
            raise RuntimeError('private-sentinel')

        def listener(snapshot):
            observed.append((snapshot, store.pin()))
            changed.set()

        store.subscribe(fault)
        store.subscribe(listener)
        with self.assertLogs('evolis.core.config.snapshot', level='WARNING') as logs:
            store.start()
            store.start()
            self.write('allow_local_cli_wake: true\n')
            self.assertTrue(changed.wait(5))
            store.close()
        self.assertNotIn('private-sentinel', '\n'.join(logs.output))
        self.assertEqual(observed, [(store.current, store.current)])
        self.assertTrue(store.current.settings.allow_local_cli_wake)
        self.write('allow_local_cli_wake: false\n')
        self.assertTrue(store.reload().settings.allow_local_cli_wake)

    def test_in_flight_reload_does_not_block_pins_or_publish_partial_state(self):
        store = self.store()
        original = store.pin()
        validating, release = Event(), Event()

        def slow(*args, **kwargs):
            validating.set()
            if not release.wait(5):
                raise TimeoutError
            return load_snapshot(*args, **kwargs)

        self.write('daemon: {request_timeout_ms: 42}\n')
        with patch('evolis.core.config.snapshot.load_snapshot', side_effect=slow), ThreadPoolExecutor() as pool:
            future = pool.submit(store.reload)
            try:
                self.assertTrue(validating.wait(5))
                self.assertIs(store.pin(), original)
            finally:
                release.set()
            self.assertEqual(future.result(5).settings.daemon.request_timeout_ms, 42)
