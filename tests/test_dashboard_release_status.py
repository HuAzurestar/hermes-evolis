"""Exercise the cached release lookup through the real listener and operator proxy."""

import json
from threading import Event
from time import monotonic, sleep
from unittest import TestCase
from unittest.mock import patch

import test_dashboard_api_runtime as runtime
from evolis.adapters.hermes.updates import Release


class ReleaseStatusTests(TestCase):
    def test_cached_lookup_requires_operator_csrf_and_never_installs(self):
        fixture = runtime.CombinedDashboardTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        site = fixture.browser_site(fixture.root / 'profiles' / 'evolis', True)
        path = '/api/v1/profiles/default/updates'
        headers = {'Origin': site.removesuffix(runtime.MOUNT), 'Cookie': 'operator=fixture',
                   'X-Evolis-CSRF': fixture.server.run_action_token}
        release = Release('v99.0.0', 'a' * 40)
        unblock = Event()

        def lookup(*, include_test):
            if not unblock.wait(5):
                raise AssertionError('Release lookup was not released by test')
            return {'stable': release} if include_test else {}

        with (patch('evolis.adapters.hermes.updates.check_releases', side_effect=lookup) as check,
              patch('evolis.adapters.hermes.updates.apply_release') as install):
            try:
                self.assertEqual(json.loads(fixture.get(path)[2])['state'], 'idle')
                check.assert_not_called()
                self.assertEqual(runtime.post_json(site + path + '/check', {'include_test': True},
                                                   {**headers, 'X-Evolis-CSRF': ''})[0], 403)
                check.assert_not_called()
                status, response = runtime.post_json(site + path + '/check', {'include_test': True}, headers)
                self.assertEqual((status, response['state']), (200, 'busy'))
                self.assertEqual(json.loads(fixture.get(path)[2])['state'], 'busy')
            finally:
                unblock.set()
            deadline = monotonic() + 3
            while monotonic() < deadline:
                code, _, raw = fixture.get(path)
                self.assertEqual(code, 200)
                response = json.loads(raw)
                if response['state'] != 'busy':
                    break
                sleep(.025)
            self.assertEqual(response['state'], 'checked')
            self.assertEqual(response['releases'], [{'channel': 'stable', 'version': '99.0.0', 'newer': True,
                                                     'tag': release.tag, 'commit': release.commit}])
            check.assert_called_once_with(include_test=True)
            install.assert_not_called()

    def test_install_requires_exact_release_and_operator_guards(self):
        fixture = runtime.CombinedDashboardTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        site = fixture.browser_site(fixture.root / 'profiles' / 'evolis', True)
        path = '/api/v1/profiles/default/updates'
        headers = {'Origin': site.removesuffix(runtime.MOUNT), 'Cookie': 'operator=fixture',
                   'X-Evolis-CSRF': fixture.server.run_action_token}
        release = Release('v99.0.0', 'a' * 40)
        service = fixture.server.update_check
        with service.lock:
            service.result = {'stable': release}
        payload = dict(channel='stable', tag=release.tag, commit=release.commit, confirm='install')
        applied = Event()

        def apply(candidate):
            self.assertEqual(candidate, release)
            applied.set()
            return None

        with (patch('evolis.adapters.hermes.updates.assert_managed_tool'),
              patch('evolis.adapters.hermes.updates.check_releases', return_value={'stable': release}),
              patch('evolis.adapters.hermes.updates.remote_version', return_value=release.version),
              patch('evolis.adapters.hermes.updates.apply_release', side_effect=apply) as install):
            for field, value in [('Origin', 'https://wrong.example'), ('X-Evolis-CSRF', '')]:
                with self.subTest(field=field):
                    self.assertEqual(runtime.post_json(site + path + '/install', payload, headers | {field: value})[0], 403)
            self.assertEqual(runtime.post_json(site + path + '/install', payload | {'commit': 'b' * 40}, headers)[0], 409)
            self.assertEqual(runtime.post_json(fixture.server.url + path + '/install', payload,
                                               {**headers, 'Origin': fixture.server.url})[0], 403)
            install.assert_not_called()
            self.assertEqual(runtime.post_json(site + path + '/install', payload, headers)[0], 202)
            self.assertTrue(applied.wait(3))
            deadline = monotonic() + 3
            while monotonic() < deadline:
                state = json.loads(fixture.get(path)[2])['state']
                if state != 'busy':
                    break
                sleep(.025)
            self.assertEqual(state, 'installed')
            self.assertEqual(runtime.post_json(site + path + '/install', payload, headers)[0], 409)
            install.assert_called_once_with(release)
