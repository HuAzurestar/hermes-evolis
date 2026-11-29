from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from evolis.dashboard_narrative import render_run_narrative
from evolis.dashboard_runs import RunViews
from evolis.dashboard_trajectory import render_trajectory
from evolis.session_binding import Caller, SessionBinding
from evolis.trajectory import TrajectoryStore
from evolis.trajectory_stats import Pricing
from evolis.workflow import CapabilityRegistry


class RunNarrativeTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = TrajectoryStore(self.root, blob_threshold=128)
        self.run_model_id = 'a' * 32
        self.path = f'/p/dev/runs/{self.run_model_id}'
        self.trajectory_path = '/p/dev/trajectory'
        self.run_model = {
            'run_id': self.run_model_id, 'task_states': {'develop': 'R', 'review': 'P'},
            'definition': {'tasks': [
                {'id': 'develop', 'task': {'title': 'Develop <draft>'}},
                {'id': 'review', 'task': {'title': 'Review'}},
            ]},
        }
        self.records = []

    def add(self, kind, *, at='2026-11-29T09:00:01Z', stage='develop', track='agent', **fields):
        return self.store.append(kind=kind, track=track, observed_at=at, trajectory_id=self.run_model_id,
                                 run_id=fields.pop('run_id', self.run_model_id),
                                 task=f'{stage}@sha256:{"1" * 64}' if stage else None, **fields)

    def render(self, *, pricing=None, **params):
        return render_run_narrative(self.run_model, {'events': self.records}, self.path, params,
                                    profile_root=self.root, trajectory_path=self.trajectory_path, pricing=pricing)

    @staticmethod
    def stage_headers(html):
        return re.findall(r'<details class="narrative-stage" open><summary>(.*?)</summary>', html)

    @staticmethod
    def pricing(*, usd_to_cny=None):
        return Pricing({('provider', 'known'): {'input_tokens': 2, 'output_tokens': 3,
                                                'cache_read_tokens': 4, 'cache_write_tokens': 5}},
                       usd_to_cny=usd_to_cny)

    def test_stage_usage_prices_only_normalized_responses_and_reports_gaps(self):
        common = {'provider': 'provider', 'model': 'known', 'session_id': 's', 'turn_id': 't'}
        usage = {'input_tokens': 0, 'output_tokens': 10, 'cache_read_tokens': 2,
                 'cache_write_tokens': 1, 'reasoning_tokens': 4}
        self.add('llm.usage', usage=usage, **common)
        self.add('llm.usage', usage={'output_tokens': 3}, **common)  # Another response, incomplete billing buckets.
        self.add('turn.finished', usage=usage, payload={'usage': usage}, **common)
        self.add('tool.finished', usage=usage, **common)
        self.add('llm.usage', track='evolis', usage=usage, **common)
        self.add('llm.usage', usage=usage, stage='foreign', **common)
        self.add('llm.usage', usage=usage, run_id='b' * 32, **common)
        self.add('llm.usage', stage='review', provider='provider', model='unlisted', usage={'output_tokens': 2})
        with patch.object(TrajectoryStore, 'resolve_payload', side_effect=AssertionError('read blob')):
            develop, review, unassigned = self.stage_headers(self.render(pricing=self.pricing(usd_to_cny=7)))
        self.assertIn('5 events · 2 model responses', develop)
        for metric in ('Input tokens: 0 (1/2 reported)', 'Output tokens: 13', 'Cache read tokens: 2',
                       'Cache write tokens: 1', 'Reasoning tokens: 4',
                       'Estimated cost: USD 0.000043 / CNY 0.000301 (1/2 priced)'):
            self.assertIn(metric, develop)
        self.assertIn('Output tokens: 2', review)
        for absent in ('Estimated cost', 'Cache read tokens', 'errors', 'observed span'):
            self.assertNotIn(absent, review)
        self.assertIn('Run-level / unassigned · 1 event', unassigned)
        self.assertIn('Output tokens: 10', unassigned)
        self.assertNotIn('Estimated cost', self.stage_headers(self.render())[0])

    def test_stage_headers_follow_business_tools_full_and_error_presets(self):
        self.records.append({'kind': 'checkout', 'source': 'evolis', 'task_name': 'develop',
                             'decision': {'action': 'revise', 'from': 'R', 'to': 'P'}})
        self.add('task.checkout', track='evolis', payload={'decision': {'action': 'revise'}})
        self.add('task_tool.finished', track='evolis', summary='business tool')
        self.add('tool.finished', outcome='error', summary='agent tool failure')
        self.add('llm.usage', usage={'output_tokens': 7}, summary='agent response')
        self.add('llm.error', outcome='error', summary='provider failure')
        for preset, expected, visible, hidden in (
            ('all', '5 events · 1 model response · Output tokens: 7 · 1 revision · 2 errors',
             ('business tool', 'agent tool failure', 'agent response', 'provider failure'), ()),
            ('business', '2 events · 1 revision', ('business tool',),
             ('agent tool failure', 'agent response', 'provider failure')),
            ('tools', '2 events · 1 error', ('business tool', 'agent tool failure'),
             ('agent response', 'provider failure')),
            ('errors', '2 events · 2 errors', ('agent tool failure', 'provider failure'),
             ('business tool', 'agent response')),
        ):
            with self.subTest(preset=preset):
                html = self.render(narrative_filter=preset)
                self.assertIn(f'value="{preset}" selected', html)
                self.assertIn(expected, self.stage_headers(html)[0])
                for marker in visible:
                    self.assertIn(marker, html)
                for marker in hidden:
                    self.assertNotIn(marker, html)
        self.assertNotIn('revision', self.stage_headers(self.render(narrative_filter='tools'))[0])
        self.assertNotIn('Output tokens', self.stage_headers(self.render(narrative_filter='errors'))[0])

    def test_run_views_forwards_pricing_and_preserves_recorded_zero_cost(self):
        (self.root / 'workflow').mkdir()
        (self.root / 'task').mkdir()
        (self.root / 'workflow/demo.yaml').write_text(
            'schema: evolis.workflow/v1\nid: demo\ntasks: [{id: develop, uses: card, rely: []}]\n',
            encoding='utf-8')
        (self.root / 'task/card.yaml').write_text(
            'title: Develop\nguide: Read only\ntools: []\nacceptance: []\n', encoding='utf-8')
        run_id = SessionBinding(self.root).run(Caller('session', 'route'), {'workflow_name': 'demo'},
                                               CapabilityRegistry({}, {}))['run_id']
        self.add('llm.usage', run_id=run_id, provider='provider', model='known', usage={
            'input_tokens': 0, 'output_tokens': 0, 'cache_read_tokens': 0, 'cache_write_tokens': 0,
        })
        views = RunViews(self.root, platform_preview=True, scope='/p/dev', profile='dev')
        path = f'/runs/{run_id}'
        header = self.stage_headers(views.render(path, pricing=self.pricing()).decode('utf-8'))[0]
        self.assertIn('>Develop</a>', header)
        self.assertIn('Estimated cost: USD 0', header)
        self.assertNotIn('CNY', header)
        self.assertNotIn('Estimated cost', self.stage_headers(views.render(path).decode('utf-8'))[0])

    def test_groups_frozen_stages_and_explicit_turns_without_guessing(self):
        identity = {'session_id': 'session-a', 'turn_id': 'turn-1'}
        self.add('turn.started', **identity)
        self.add('tool.finished', tool='verify', summary='finished within turn', **identity)
        self.add('subagent.finished', summary='delegated within turn', **identity)
        self.add('tool.started', summary='same turn ID in another session', session_id='session-b', turn_id='turn-1')
        self.add('tool.finished', summary='unpaired without a session', turn_id='turn-1')
        self.add('turn.started', at='2026-11-29T09:00:00Z', stage='review', summary='earlier review')
        self.add('child.span', track='evolis', stage='foreign', summary='unassigned child')
        self.add('turn.started', summary='different Run', run_id='b' * 32)
        html = self.render()
        self.assertIn(f'href="{self.path}/tasks/develop">Develop &lt;draft&gt;</a>', html)
        self.assertLess(html.index('Develop &lt;draft&gt;'), html.index('>Review</a>'))
        turn = html.split('Turn turn-1 · Session session-a · 3 recorded events', 1)[1].split('</details>', 1)[0]
        self.assertIn('finished within turn', turn)
        self.assertIn('delegated within turn', turn)
        self.assertNotIn('unpaired without a session', turn)
        self.assertIn('Turn turn-1 · Session session-b · 1 recorded events', html)
        self.assertIn('unpaired without a session', html)
        self.assertIn('unassigned child', html.split('Run-level / unassigned')[1])
        self.assertNotIn('different Run', html)

    def test_chronology_stable_ties_utc_machine_time_and_unknown_last(self):
        self.records.extend([
            {'kind': 'bind', 'source': 'evolis', 'revision': 0, 'task_name': None},
            {'kind': 'checkout', 'source': 'evolis', 'revision': 1, 'task_name': 'develop',
             'observed_at': '2026-11-29T17:00:01+08:00',
             'decision': {'action': 'success', 'from': 'R', 'to': 'S'}},
        ])
        self.add('task.checkout', track='evolis', summary='duplicate Checkout projection')
        self.add('turn.started', at='2026-11-29T09:00:00Z', stage='review', summary='first in time')
        self.add('tool.started', summary='later at same time')
        html = self.render(narrative_order='chronological')
        self.assertIn('value="chronological" selected', html)
        self.assertIn('<time datetime="2026-11-29T09:00:01+00:00"', html)
        self.assertRegex(html, r'>2026-11-\d{2} \d{2}:\d{2}:\d{2}\.000[+-]\d{2}:\d{2}</time>')
        labels = ['first in time', 'success · R → S', 'later at same time', 'Time not recorded']
        self.assertEqual(sorted(labels, key=html.index), labels)
        self.assertNotIn('duplicate Checkout projection', html)
        self.assertIn('Stage: review', html)

    def test_filters_keep_zero_metrics_and_only_recorded_failures(self):
        self.add('tool.finished', summary='tool summary', outcome='ok', duration_ms=0)
        self.add('llm.usage', summary='model summary', usage={'input_tokens': 0, 'output_tokens': 7})
        self.add('llm.error', summary='provider failure', error_kind='provider_error', outcome='error')
        self.add('child.span', track='evolis', summary='child summary', outcome='interrupted')
        for preset, yes, no in (
            ('tools', ['tool summary', 'Duration (ms): 0'], ['model summary', 'child summary']),
            ('model', ['model summary', 'Input tokens: 0', 'Output tokens: 7', 'provider failure'],
             ['tool summary', 'child summary', 'Reasoning tokens']),
            ('errors', ['provider failure', 'Error: provider_error', 'child summary'], ['tool summary', 'model summary']),
            ('delegation', ['child summary'], ['tool summary', 'provider failure']),
            ('unknown', ['tool summary', 'model summary', 'child summary'], []),
        ):
            with self.subTest(preset=preset):
                html = self.render(narrative_filter=preset)
                for label in yes:
                    self.assertIn(label, html)
                for label in no:
                    self.assertNotIn(label, html)

    def test_default_never_loads_payload_raw_link_uses_scoped_blob_route(self):
        raw = self.add('tool.finished', summary='Summary <draft> & text',
                       payload={'password': 'never-show', 'result': '<raw>\ud800' + 'x' * 200})
        with patch.object(TrajectoryStore, 'events', side_effect=AssertionError('read full event')), \
                patch.object(TrajectoryStore, 'resolve_payload', side_effect=AssertionError('read blob')):
            html = self.render()
        self.assertIn('Summary &lt;draft&gt; &amp; text', html)
        self.assertIn(f'href="{self.trajectory_path}/{raw}?run_id={self.run_model_id}"', html)
        self.assertNotIn('payload_ref', html)
        self.assertNotIn('&lt;raw&gt;', html)
        self.assertNotIn('never-show', html)
        html.encode('utf-8')

        def raw_detail():
            return render_trajectory(self.root, self.trajectory_path, f'/trajectory/{raw}',
                                     {'run_id': self.run_model_id}, lambda _, body, **kw: body)

        detail = raw_detail()
        self.assertIn('&lt;raw&gt;\\ud800', detail)
        self.assertIn('[REDACTED]', detail)
        self.assertNotIn('never-show', detail)
        next(self.store.blobs.glob('*.json')).write_text('"corrupt"', encoding='utf-8')
        self.assertIn('failed verification', raw_detail())

    def test_missing_and_corrupt_store_preserve_run_facts(self):
        html = self.render()
        self.assertIn('No narrative events recorded.', html)
        self.assertIn('No trajectory events recorded for this Run.', html)
        self.assertFalse(self.store.root.exists())
        self.records.append({'kind': 'checkout', 'source': 'evolis', 'task_name': 'develop', 'revision': 3,
                             'decision': {'action': 'blocked', 'from': 'R', 'to': 'B', 'private': 'not shown'}})
        self.assertIn('blocked · R → B', self.render())
        self.add('turn.started')
        self.store.index.write_bytes(b'not a database')
        html = self.render(narrative_filter='errors')
        self.assertIn('Trajectory records could not be read.', html)
        self.assertIn('blocked · R → B', html)
        self.assertNotIn('not shown', html)

    def test_sparse_agent_observations_only_suppress_explicit_legacy_duplicate(self):
        common = {'source': 'hermes', 'kind': 'hook', 'hook': 'pre_tool_call', 'task_name': 'develop',
                  'session_id': 'session', 'turn_id': 'turn', 'revision': 1}
        self.records.extend([
            {**common, 'tool_call_id': 'call-a', 'tool_name': 'duplicate-marker'},
            {**common, 'tool_call_id': 'call-b', 'tool_name': 'legacy-only-marker'},
            {**common, 'tool_call_id': 'call-a', 'session_id': 'other', 'tool_name': 'other-session-marker'},
        ])
        self.add('tool.started', tool='modern-marker', session_id='session', turn_id='turn', tool_call_id='call-a')
        html = self.render(narrative_filter='tools')
        self.assertNotIn('duplicate-marker', html)
        for marker in ('legacy-only-marker', 'other-session-marker', 'modern-marker'):
            self.assertIn(marker, html)
