import io
import json
import sqlite3
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from evolis.core.run_store import RunStore
from evolis.core.trajectory.trajectory import TrajectoryStore
from evolis.core.trajectory.trajectory_business import guide_fingerprint
from evolis.core.trajectory.trajectory_rsi_cohort import CohortQuery, cohort_report
from evolis.core.trajectory.trajectory_stats import BILLABLE, Pricing
from evolis.core.trajectory.v1_store import SQLiteTrajectoryStore
from evolis.core.workflow import CapabilityRegistry
from evolis.ports.trajectory import EVENT_SCHEMA, RUN_HEADER_SCHEMA, RunHeader, TrajectoryEvent
from evolis.surfaces.cli.cli import main


class CohortTests(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.root = Path(home.name)
        for folder in ('workflow', 'task'):
            (self.root / folder).mkdir()
        self.runs = RunStore(self.root)
        self.log = TrajectoryStore(self.root)
        self.v1 = SQLiteTrajectoryStore.for_profile(self.root)

    def sample(self, guide='one', *, workflow='build', state='S', elapsed: int | None = 1000):
        (self.root / 'workflow' / f'{workflow}.yaml').write_text(
            f'schema: evolis.workflow/v1\nid: {workflow}\ntasks:\n  - {{id: check, uses: check, rely: []}}\n')
        (self.root / 'task' / 'check.yaml').write_text(
            f'title: Check\nguide: {guide}\ntools: []\nacceptance: []\n')
        snapshot = self.runs.create(workflow, CapabilityRegistry({}, {}))
        run = snapshot['run_id']
        guide_id = guide_fingerprint(snapshot['definition']['tasks'][0])
        if not guide_id:
            self.fail('Expected guide fingerprint')
        fp = guide_id.split('@sha256:')[1]
        self.runs.commit(run, expected_revision=0, task_states={'check': 'R'},
                         decision={'kind': 'checkout', 'action': 'claim', 'task_name': 'check', 'from': 'P', 'to': 'R'})
        if state != 'R':
            finish = {'kind': 'checkout', 'action': 'success' if state == 'S' else 'fail',
                      'task_name': 'check', 'from': 'R', 'to': state}
            if elapsed is not None:
                created = datetime.fromisoformat(snapshot['created_at'])
                finish['observed_at'] = (created + timedelta(milliseconds=elapsed)).isoformat()
            self.runs.commit(run, expected_revision=1, task_states={'check': state}, decision=finish)
        return run, fp

    def add(self, run, kind, track='evolis', **fields):
        self.log.append(trajectory_id=run, run_id=run, track=track, kind=kind, **fields)

    def header(self, run, *, model=None):
        header = RunHeader.model_validate({
            'schema': RUN_HEADER_SCHEMA, 'run_id': run, 'repository': 'owner/repo', 'sha': 'a' * 40,
            'experiment_vector': {'asset_refs': {'prompt': 'private-ref'}, 'fingerprints': {'prompt': 'b' * 64},
                                  'runtime': 'hermes', 'model': model, 'tier': 1, 'baseline': {'primary': 'c' * 40}},
            'work_snapshot': {'repositories': {'primary': {'head_sha': 'a' * 40, 'dirty': False}}},
        })
        self.v1.write_header(header, requirement_snapshot=b'private requirement')

    def event(self, run, kind, **fields):
        self.v1.append_event(TrajectoryEvent.model_validate_json(json.dumps({
            'schema': EVENT_SCHEMA, 'run_id': run, 'event_type': kind, 'ts': '2026-04-01T00:00:00Z', **fields,
        })))

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = main(['trajectory', 'cohort', '--profile-root', str(self.root), *args])
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def files(self):
        return {p.relative_to(self.root): (p.stat().st_mtime_ns, p.read_bytes())
                for p in self.root.rglob('*') if p.is_file()}

    def test_same_workflow_two_real_guides_and_signed_differences(self):
        old, baseline = self.sample(elapsed=3000)
        failed, _ = self.sample(state='F', elapsed=1000)
        new, candidate = self.sample('two', elapsed=500)
        self.sample(workflow='other')
        self.add(old, 'run.stalled_alert')
        for _ in range(2):
            self.add(old, 'task.checkout', payload={'decision': {'action': 'revise'}})
        for run, count in ((old, 7), (failed, 3), (new, 4)):
            self.add(run, 'llm.usage', 'agent', usage={'input_tokens': count, 'output_tokens': 1})
            self.add(run, 'turn.finished', 'agent', usage={'input_tokens': 900}, duration_ms=50000)
        query = CohortQuery(workflow='build', baseline=baseline, candidate=candidate)
        report = cohort_report(self.root, query)
        self.assertEqual(len(report['cohorts']), 2)
        groups = {g['fingerprint']: g['metrics'] for g in report['cohorts']}
        self.assertEqual(groups[baseline]['runs'], 2)
        self.assertEqual(groups[baseline]['success_rate'], 0.5)
        self.assertEqual(groups[baseline]['rework_rate'], 0.5)
        self.assertEqual(groups[baseline]['friction_free_first_pass_rate'], 0)
        self.assertEqual(groups[candidate]['rework_rate'], 0)
        self.assertEqual(groups[candidate]['friction_free_first_pass_rate'], 1)
        comparison = report['comparison']
        if not comparison:
            self.fail('Missing comparison')
        delta = comparison['delta']
        self.assertEqual(delta['friction_density'], -0.5)
        self.assertEqual(delta['mean_duration_ms'], -1500)
        self.assertEqual(delta['input_tokens'], -6)
        self.assertEqual(delta['mean_input_tokens'], -1)
        self.assertIsNone(delta['cost_usd'])
        self.assertIsNone(delta['cache_write_tokens'])
        self.assertEqual(len(cohort_report(self.root)['cohorts']), 3)
        args = ('--workflow', 'build', '--baseline', baseline, '--candidate', candidate)
        code, output, error = self.cli(*args, '--json')
        self.assertEqual((code, error), (0, ''))
        self.assertEqual(json.loads(output), report)
        self.assertIn('candidate-baseline', self.cli(*args)[1])

    def test_v1_only_profile_reads_header_and_distinct_models_without_creating_index(self):
        run, _ = self.sample()
        self.log.root.rename(self.root / 'archived-legacy')
        self.header(run, model='first')
        self.event(run, 'friction_detected', friction_code='F2', model_id='second')
        self.event(run, 'human_decision', model_id='second')
        before = self.files()
        report = cohort_report(self.root, CohortQuery(group_by='model'))
        self.assertEqual(len(report['cohorts']), 2)
        for group in report['cohorts']:
            self.assertEqual(group['workflow'], 'build')
            for key in ('runs', 'success_rate', 'friction_density', 'human_decisions'):
                self.assertEqual(group['metrics'][key], 1)
        self.assertEqual(json.loads(self.cli('--json', '--group-by', 'model')[1]), report)
        self.assertEqual(self.files(), before)
        self.assertFalse(self.log.root.exists())

    def test_mixed_models_prefer_provider_for_matching_name_only(self):
        run, _ = self.sample()
        query = CohortQuery(group_by='model')
        self.add(run, 'llm.usage', 'agent', model='same', provider='p1')
        original, = cohort_report(self.root, query)['cohorts']
        self.header(run, model='same')
        self.event(run, 'friction_detected', friction_code='F2', model_id='same')
        mixed, = cohort_report(self.root, query)['cohorts']
        self.assertEqual(mixed['fingerprint'], original['fingerprint'])
        self.assertEqual(mixed['metrics']['friction_density'], 1)
        self.add(run, 'turn.finished', 'agent', model='same')
        self.add(run, 'turn.finished', 'agent', model='other')
        self.add(run, 'llm.usage', 'agent', model='same', provider='p2')
        self.event(run, 'human_decision', model_id='other')
        self.assertEqual(len(cohort_report(self.root, query)['cohorts']), 3)
        self.add(run, 'llm.usage', 'agent', model='other', provider='p1')
        self.assertEqual(len(cohort_report(self.root, query)['cohorts']), 3)

    def test_human_decisions_only_count_evolis_results(self):
        run, _ = self.sample()
        for count, kind in enumerate(('run.interaction_result', 'run.clarify_result'), start=1):
            self.add(run, kind)
            self.add(run, kind, 'agent')
            group, = cohort_report(self.root)['cohorts']
            self.assertEqual(group['metrics']['human_decisions'], count)

    def test_v1_diagnostics_requirement_and_cost_without_side_effects(self):
        run, _ = self.sample()
        self.header(run)
        self.event(run, 'human_decision')
        self.event(run, 'friction_detected', friction_code='F2')
        self.event(run, 'friction_detected', friction_code='F7')
        self.event(run, 'llm.usage', tokens={'input': 4, 'output': 2, 'reasoning': 1},
                   cost={'usd': 0.25, 'source': 'observed'}, model_id='private-model')
        before = self.files()
        query = CohortQuery(group_by='asset_fp', asset='prompt')
        report = cohort_report(self.root, query)
        self.assertEqual(before, self.files())
        self.assertNotIn('private', json.dumps(report))
        self.assertNotIn(run, json.dumps(report))
        group, = report['cohorts']
        self.assertEqual(group['fingerprint'], 'b' * 64)
        metrics = group['metrics']
        self.assertEqual(metrics['friction_density'], 2)
        self.assertAlmostEqual(float(str(group['delta_vs_v03']['friction_density'])), 0.03)
        self.assertEqual(metrics['friction_rate'], 1)
        self.assertEqual(metrics['friction_free_first_pass_rate'], 0)
        self.assertEqual(metrics['human_decisions'], 1)
        self.assertEqual(metrics['requirement_snapshots'], 1)
        self.assertEqual(metrics['output_tokens'], 2)
        self.assertEqual(metrics['reasoning_tokens'], 1)
        self.assertEqual(metrics['cost_usd'], '0.25')
        self.event(run, 'llm.usage', tokens={'input': 1})
        metrics = cohort_report(self.root)['cohorts'][0]['metrics']
        self.assertIsNone(metrics['cost_usd'])
        self.assertIsNone(metrics['output_tokens'])
        self.assertEqual(metrics['input_tokens'], 5)
        self.assertEqual(metrics['priced_events'], 1)

    def test_provider_model_runtime_assets_and_pricing(self):
        old, baseline = self.sample()
        new, candidate = self.sample('two')
        for run, provider, count in ((old, 'p1', 20), (new, 'p2', 0)):
            for _ in range(2):
                self.add(run, 'llm.usage', 'agent', model='private-model', provider=provider, agent_runtime='hermes',
                         active_skills=['private-skill'], usage={'input_tokens': count})
        for dimension, n in [('model', 2), ('runtime', 1), ('asset_fp', 2)]:
            report = cohort_report(self.root, CohortQuery(group_by=dimension))
            self.assertEqual(len(report['cohorts']), n)
            self.assertEqual([g['metrics']['runs'] for g in report['cohorts']], [2] if n == 1 else [1, 1])
            self.assertNotIn('private', json.dumps(report))
        self.assertEqual(len(cohort_report(self.root, CohortQuery(group_by='asset_fp', asset='task'))['cohorts']), 2)
        skill, = cohort_report(self.root, CohortQuery(group_by='asset_fp', asset='skill'))['cohorts']
        self.assertIsNotNone(skill['fingerprint'])
        self.assertEqual(skill['metrics']['runs'], 2)
        prices = Pricing({(p, 'private-model'): {**dict.fromkeys(BILLABLE, 0), 'input_tokens': 5}
                          for p in ('p1', 'p2')})
        report = cohort_report(self.root, CohortQuery('build', baseline=baseline, candidate=candidate), pricing=prices)
        comparison = report['comparison']
        if not comparison:
            self.fail('Missing price comparison')
        self.assertEqual(Decimal(str(comparison['delta']['cost_usd'])), Decimal('-0.0002'))

    def test_live_wal_and_multiple_exposures_without_join_fanout(self):
        run, baseline = self.sample()
        self.header(run)
        other = 'f' * 64
        for _ in range(2):
            self.add(run, 'task.checkout', fingerprints={'guide': 'check@sha256:' + other})
        with closing(sqlite3.connect(self.root / 'evolis' / 'storage.sqlite3')) as db:
            db.execute('SELECT COUNT(*) FROM trajectory_events').fetchone()
            self.event(run, 'friction_detected', friction_code='F1')
            report = cohort_report(self.root)
        self.assertEqual([g['fingerprint'] for g in report['cohorts']], [baseline, other])
        for group in report['cohorts']:
            self.assertEqual(group['metrics']['runs'], 1)
            self.assertEqual(group['metrics']['friction_density'], 1)

    def test_absent_index_with_published_history_fails_without_replay(self):
        self.sample()
        self.log.index.unlink()
        before = self.files()
        self.assertEqual(self.cli('--json')[0], 1)
        self.assertEqual(self.files(), before)

    def test_unfinished_missing_labels_and_unknown_run(self):
        run, _ = self.sample(state='R')
        self.add(run, 'task.checkout', outcome='ok')
        self.add('other', 'task.checkout', outcome='ok')
        report = cohort_report(self.root, CohortQuery(group_by='model'))
        self.assertEqual(report['unmatched_runs'], 1)
        row, = report['cohorts']
        self.assertIsNone(row['fingerprint'])
        self.assertIsNone(row['metrics']['mean_duration_ms'])
        self.assertIsNone(row['metrics']['input_tokens'])
        self.assertEqual(row['metrics']['success_rate'], 0)

    def test_revise_alone_and_exact_revision_duration(self):
        run, _ = self.sample(elapsed=None)
        self.add(run, 'task.checkout', payload={'decision': {'action': 'revise'}})
        self.add(run, 'run.interaction_result')
        metrics = cohort_report(self.root)['cohorts'][0]['metrics']
        self.assertEqual(metrics['duration_samples'], 1)
        self.assertEqual(metrics['human_decisions'], 1)
        self.assertEqual(metrics['friction_density'], 0)
        self.assertEqual(metrics['friction_free_first_pass_rate'], 0)

    def test_empty_missing_and_invalid_selections(self):
        before = self.files()
        self.assertEqual(cohort_report(self.root)['cohorts'], [])
        self.assertEqual(self.cli('--baseline', 'bad')[0], 2)
        self.assertEqual(self.cli('--asset', 'prompt')[0], 2)
        self.assertEqual(self.cli('--workflow', 'build', '--baseline', 'a', '--candidate', 'a')[0], 2)
        self.assertEqual(self.cli('--workflow', 'build', '--baseline', 'a', '--candidate', 'b')[0], 1)
        self.assertEqual(before, self.files())
        self.assertFalse(self.log.root.exists())

    def test_incompatible_index_is_not_repaired(self):
        self.sample()
        with closing(sqlite3.connect(self.log.index)) as db:
            db.execute('PRAGMA user_version=99')
        before = self.files()
        code, output, error = self.cli('--json')
        self.assertEqual((code, output), (1, ''))
        self.assertNotIn(str(self.root), error)
        self.assertEqual(before, self.files())
