"""Read a real committed operator question through the loopback Dashboard API."""

import json

from test_dashboard_discovery import DashboardHTTPCase

from evolis.core.checkout import Checkout
from evolis.core.interaction import begin_interaction
from evolis.core.session_binding import Caller, SessionBinding


class RepositoryPathsInteractionHTTPTests(DashboardHTTPCase):
    def test_run_detail_and_approval_shortlist_keep_relative_choices(self):
        binding = SessionBinding(self.root / 'profiles' / 'evolis')
        Checkout(binding, {}).submit(Caller('fixture', 'route'), 'A', 'claim')
        snapshot = binding.store.read(self.run_id)
        choice = 'web/src/generated/dashboard-api.v1.ts'
        question = 'Sync src/evolis/contracts/dashboard_train.py?'
        begin_interaction(
            binding.store, self.run_id, expected_revision=snapshot['revision'], task_name='A',
            claim_id=snapshot['control']['claims']['A']['claim_id'], turn_id='fixture-turn', call_id='fixture-call',
            reason='Review contract export', mode='question',
            questions=[{'kind': 'single_select', 'question': question,
                        'choices': [choice, 'docs/contracts/dashboard-openapi.v1.json']}],
        )

        base = '/api/v1/profiles/evolis/runs'
        status, _, body = self.get(f'{base}/{self.run_id}')
        self.assertEqual(status, 200)
        detail = json.loads(body)
        self.assertIs(detail['answerable'], True)
        row, = detail['pending_interaction']['questions']
        self.assertEqual((row['question'], row['choices'][0]), (question, choice))

        status, _, body = self.get(base + '?sort=waiting_asc')
        self.assertEqual(status, 200)
        listed, = json.loads(body)['items']
        self.assertEqual(listed['run_id'], self.run_id)
        self.assertIs(listed['answerable'], True)
