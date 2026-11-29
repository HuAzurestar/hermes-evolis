from pathlib import Path
import tempfile
from typing import Any
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from evolis.dashboard_runs import RunViews
from evolis.dashboard_trajectory import render_insights, render_trajectory
from evolis.trajectory import TrajectoryStore
from evolis.trajectory_stats import BILLABLE, Pricing


class DashboardInsightsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = TrajectoryStore(self.root, blob_threshold=128)
        self.views = RunViews(self.root, platform_preview=True, scope='/p/sample', profile='sample')
        self.path = '/p/sample/trajectory'

    def add(self, kind='turn.finished', track='agent', **fields):
        return self.store.append(kind=kind, track=track, trajectory_id='journey', **fields)

    def render(self, pricing=None, **params):
        with patch.object(TrajectoryStore, 'events', side_effect=AssertionError('read full envelope')), \
                patch.object(TrajectoryStore, 'resolve_payload', side_effect=AssertionError('read payload')):
            return render_insights(self.root, self.path, params, self.views._page, pricing=pricing).decode()

    def test_cross_run_session_filters_and_existing_shell(self):
        older = self.add(summary='Verify first', run_id='one', workflow='verify@a',
                         task='review@a', tool='inspect', error_kind='network',
                         observed_at='2026-04-02T00:00:00Z', payload='sensitive blob marker' * 30)
        other_run = self.add(summary='Second run', run_id='two', workflow='other@a',
                             observed_at='2026-04-02T01:00:00Z')
        unbound = self.add(summary='VERIFY <b> & session', session_id='local & safe',
                           observed_at='2026-04-02T02:00:00Z', payload={'message': 'raw marker'})
        self.add('task.checkout', track='evolis', summary='Business decision')
        before = self.store.log.read_bytes()
        html = self.render()
        self.assertIn('<h1>Insights</h1>', html)
        self.assertIn(f'href="{self.path}" aria-current="page"', html)
        self.assertIn(f'action="{self.path}"', html)
        self.assertIn('Showing events 1–4 of 4, newest first.', html)
        self.assertLess(html.index(unbound), html.index(other_run))
        self.assertLess(html.index(other_run), html.index(older))
        self.assertIn('VERIFY &lt;b&gt; &amp; session', html)
        self.assertNotIn('sensitive blob marker', html)
        self.assertNotIn('raw marker', html)
        self.assertNotIn('payload_ref', html)
        filtered = self.render(track='agent', workflow='verify@a', task='review@a', tool='inspect',
                               error_kind='network', q='verify', run_id='one')
        self.assertIn(older, filtered)
        self.assertNotIn(unbound, filtered)
        self.assertNotIn(other_run, filtered)
        for field in ('track', 'workflow', 'task', 'tool', 'error_kind', 'run_id'):
            with self.subTest(field=field):
                self.assertIn('No matching trajectory events.', self.render(**{field: 'missing'}))
        session = self.render(session_id='local & safe', q='verify')
        self.assertIn(unbound, session)
        self.assertNotIn(older, session)
        self.assertIn('No matching trajectory events.', self.render(q='raw marker'))
        self.assertEqual(before, self.store.log.read_bytes())

    def test_pagination_and_raw_back_link_keep_the_selection(self):
        oldest = self.add(summary='First & only on last page', session_id='session & 1', payload={'body': '<raw>'})
        for _ in range(25):
            self.add(session_id='session & 1')
        params = {'session_id': 'session & 1', 'group_by': 'model'}
        first = self.render(**params)
        self.assertEqual(first.count('View raw detail'), 25)
        link = self.path + '?' + urlencode({**params, 'page': '2'}).replace('&', '&amp;')
        self.assertIn(f'href="{link}"', first)
        second = self.render(**params, page='2')
        query = urlencode({**params, 'view': 'insights', 'page': '2'}).replace('&', '&amp;')
        self.assertIn(f'href="{self.path}/{oldest}?{query}"', second)
        self.assertIn('Showing events 26–26 of 26', second)
        raw = render_trajectory(self.root, self.path, '/trajectory/' + oldest,
                                {**params, 'view': 'insights', 'page': '2'}, self.views._page).decode()
        self.assertIn(f'href="{link}" rel="noreferrer">Back to Insights', raw)
        self.assertIn('&lt;raw&gt;', raw)
        self.assertIn('No events on this page.', self.render(**params, page='999999999'))

    def test_groups_metrics_and_pricing_from_observed_metadata(self):
        common: dict[str, Any] = dict(
            workflow='verify@old', task='review@a', run_id='one', provider='vendor', model='model',
            fingerprints={'workflow': 'verify@fingerprint', 'prompt': 'system@fingerprint'},
            active_skills=['helper@sha256:a', 'helper@sha256:a'])
        self.add(outcome='ok', duration_ms=100, **common)
        self.add(outcome='error', duration_ms=500, error_kind='oops <x>', **common)
        self.add(outcome='blocked', error_kind='oops <x>', **common)
        self.add('task.checkout', track='evolis', payload={'decision': {'action': 'revise'}, 'large': 'x' * 400},
                 **common)
        self.add('task.checkout', track='evolis', payload={'decision': {'action': 'success'}}, **common)
        usage = dict(input_tokens=100, output_tokens=0, cache_read_tokens=100, cache_write_tokens=0)
        self.add('llm.usage', usage=usage, **common)
        self.add('llm.usage', provider='other', model='model', usage={'output_tokens': 1})
        pricing = Pricing({('vendor', 'model'): dict.fromkeys(BILLABLE, 5)}, usd_to_cny=7)
        for dimension, label in (('workflow', 'verify@fingerprint'), ('task', 'review@a'),
                                 ('prompt', 'system@fingerprint'), ('skill', 'helper@sha256:a'),
                                 ('model', 'vendor / model')):
            with self.subTest(dimension=dimension):
                html = self.render(pricing, group_by=dimension)
                group = html.split(f'<summary>{label}</summary>', 1)[1].split('</details>', 1)[0]
                for metric in ('Success rate', 'Failure rate', 'Blocked rate'):
                    self.assertIn(f'<dt>{metric}</dt><dd>33.3%</dd>', group)
                for label, value in (('Rework rate', '50.0%'), ('Output tokens', '0 (1 reporting)'),
                                     ('Cache hit rate', '50.0%'), ('P50 (ms)', '100'), ('P95 (ms)', '500'),
                                     ('USD ($)', '0.001'), ('CNY (¥)', '0.007')):
                    self.assertIn(f'<dt>{label}</dt><dd>{value}</dd>', group)
                self.assertIn('<li>oops &lt;x&gt;: 2</li>', html)
                self.assertIn('<dd>1 / 1</dd>', html)
        self.assertIn('<summary>other / model</summary>', self.render(group_by='model'))

    def test_real_versions_deltas_and_missing_or_ambiguous_cohorts(self):
        versions = ('helper@sha256:a', 'helper@sha256:b')
        for n, version in enumerate(versions):
            common: dict[str, Any] = dict(active_skills=[version], provider='vendor', model='model')
            self.add(outcome='ok' if n else 'error', duration_ms=100 + n * 20, **common)
            if n:
                self.add(outcome='ok', duration_ms=180, **common)
            self.add('task.checkout', track='evolis',
                     payload={'decision': {'action': 'success' if n else 'revise'}}, **common)
            self.add('llm.usage', usage={'input_tokens': 100 * (n + 1)}, **common)
        self.add(outcome='interrupted', duration_ms=9000, active_skills=list(versions))
        self.add(outcome='blocked', duration_ms=6000, skill='helper')
        params = {'compare_by': 'skill', 'version_a': versions[0], 'version_b': versions[1]}
        pricing = Pricing({('vendor', 'model'): {key: 10 if key == 'input_tokens' else 0 for key in BILLABLE}},
                          usd_to_cny=7)
        html = self.render(pricing, **params)
        for expected in ('3 matching events', '4 matching events', 'Excluded 1 event',
                         'A: 0.0% · B: 100.0% · Δ: +100.0 pp', 'A: 100.0% · B: 0.0% · Δ: -100.0 pp',
                         'A: 100.0 · B: 150.0 · Δ: +50.0', 'A: 100 · B: 200 · Δ: +100',
                         'A: 0.001 · B: 0.002 · Δ: +0.001', 'A: 0.007 · B: 0.014 · Δ: +0.007',
                         '<option value="helper@sha256:a" selected>helper@sha256:a</option>'):
            self.assertIn(expected, html)
        self.assertIn('no unambiguous observations', self.render(**{**params, 'version_b': 'helper@missing'}))
        self.assertIn('two distinct versions of the same asset',
                      self.render(**{**params, 'version_b': 'different@sha256:b'}))
        self.assertIn('two distinct versions of the same asset',
                      self.render(**{**params, 'version_b': versions[0]}))
        self.add('llm.usage', active_skills=[versions[1]], provider='unknown')
        self.assertIn('A: 0.001 · B: 0.002 · Δ: Not reported', self.render(pricing, **params))

    def test_workflow_and_prompt_comparison_respects_filtered_terminal_and_fingerprint(self):
        for ref, outcome in (('a', 'ok'), ('b', 'blocked')):
            self.add('task.checkout', track='evolis', workflow='verify@moving', prompt='guide@moving',
                     fingerprints={'workflow': f'verify@{ref}', 'prompt': f'guide@{ref}'}, outcome=outcome)
        self.add('task.checkout', track='agent', workflow='verify@a', prompt='guide@a', outcome='error')
        for dimension, asset in (('workflow', 'verify'), ('prompt', 'guide')):
            with self.subTest(dimension=dimension):
                html = self.render(track='evolis', outcome_kind='task.checkout', compare_by=dimension,
                                   version_a=f'{asset}@a', version_b=f'{asset}@b')
                self.assertIn('A: 100.0% · B: 0.0% · Δ: -100.0 pp', html)
                self.assertEqual(html.count('1 matching events'), 2)
                self.assertNotIn(f'<option value="{asset}@moving">', html)

    def test_empty_store_and_invalid_selectors_stay_read_only(self):
        empty = self.render(outcome_kind='not-a-terminal', group_by='unknown', compare_by='unknown')
        self.assertIn('No trajectory events recorded.', empty)
        self.assertIn('Outcomes use only <code>turn.finished</code>', empty)
        self.assertIn('<dt>USD ($)</dt><dd>Not reported</dd>', empty)
        self.assertFalse(self.store.root.exists())
