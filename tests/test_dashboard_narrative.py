from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from evolis.dashboard_narrative import render_run_narrative
from evolis.dashboard_trajectory import render_trajectory
from evolis.trajectory import TrajectoryStore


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

    def render(self, **params):
        return render_run_narrative(self.run_model, {'events': self.records}, self.path, params,
                                    profile_root=self.root, trajectory_path=self.trajectory_path)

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
