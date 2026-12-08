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
            self.assertEqual(response['releases'], [{'channel': 'stable', 'version': '99.0.0', 'newer': True}])
            check.assert_called_once_with(include_test=True)
            install.assert_not_called()
