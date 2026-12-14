"""Match synthetic provider rows to a real local Pack plan; no network or provider writes."""

from copy import deepcopy

import test_train_actions_plan as fixture

from evolis.train import actions

__all__: list[str] = []


class MatchTests(fixture.PlanFixture):
    def check_multiple_jobs(self, inputs):
        plan, pin, run, jobs, commit = inputs
        job = jobs['jobs'][0]
        other = dict(job, id=813, name='secondary')
        rows = dict(total_count=2, jobs=[other, job])
        match = actions.match_attempt(plan, pin, run, rows, commit)
        if not match or match['job_ids'] != {'secondary': 813, 'integration': 812}:
            self.fail(match)
        for bad in (jobs, dict(rows, jobs=[other, other]), dict(rows, jobs=[job, dict(other, id=812)])):
            if actions.match_attempt(plan, pin, run, bad, commit):
                self.fail('Incomplete or duplicate required job admitted')

    def check_mismatches(self, inputs):
        plan, pin, run, jobs, commit = inputs
        job = jobs['jobs'][0]
        for key, value in (('id', 804), ('id', 806), ('run_attempt', 2), ('workflow_id', 40),
                           ('head_sha', 'a' * 40), ('head_branch', 'develop'), ('event', 'pull_request'),
                           ('path', '.github/workflows/release-ci.yml'), ('display_title', 'Evolis Pack: old'),
                           ('created_at', '2026-12-14T09:59:59Z'), ('repository', {'full_name': 'other/repo'}),
                           ('status', 'in_progress'), ('conclusion', 'cancelled'), ('run_attempt', True)):
            if actions.match_attempt(plan, pin, dict(run, **{key: value}), jobs, commit) is not None:
                self.fail(f'Credited mismatched run {key}')
        for key, value in (('id', True), ('run_id', 804), ('run_attempt', 2), ('head_sha', 'a' * 40),
                           ('name', 'other'), ('status', 'queued'), ('conclusion', 'skipped'),
                           ('conclusion', 'failure'), ('conclusion', 'timed_out')):
            if actions.match_attempt(plan, pin, run, dict(jobs, jobs=[dict(job, **{key: value})]), commit):
                self.fail(f'Credited mismatched job {key}')
        for rows in (dict(jobs, total_count=2), dict(jobs, jobs=[]), dict(total_count=2, jobs=[job, job]), {}):
            if actions.match_attempt(plan, pin, run, rows, commit):
                self.fail('Partial or duplicate job response')

        rerun = dict(jobs, jobs=[dict(job, run_attempt=2)])
        if actions.match_attempt(plan, dict(pin, actions_attempt=2), dict(run, run_attempt=2), rerun, commit):
            self.fail('A rerun is not a fresh workflow_dispatch')
        probe = f"pack-probe-2-{plan['base_sha']}-{plan['trigger_id']}"
        for branch in (None, '', '   ', probe, 'develop', 'pack-' + 'f' * 64):
            if actions.match_attempt(plan, dict(pin, branch=branch), dict(run, head_branch=branch), jobs, commit):
                self.fail('Non-Pack staging branch correlated')

    def test_multiple_jobs_require_distinct_exact_ids(self):
        workflow = fixture._YAML + "  secondary:\n    runs-on: ubuntu-latest\n    steps: [{run: 'python --version'}]\n"
        self.configure(dict(fixture._CONFIG, required_checks=['integration', 'secondary']), workflow)
        self.check_multiple_jobs(self.inputs())

    def inputs(self):
        self.prepare(conflict=False)
        plan = self.plan()['plan']
        trigger = plan['trigger_id']
        start = '2026-12-14T10:00:00Z'
        pin = dict(trigger_id=trigger, actions_run_id=805, actions_attempt=1, workflow_id=78,
                   branch='pack-' + trigger, not_before=start, after_run_id=804)
        run = dict(id=805, run_attempt=1, workflow_id=78, head_sha=plan['head_sha'], head_branch=pin['branch'],
                   event='workflow_dispatch', path='.github/workflows/pack.yml', created_at=start,
                   display_title='Evolis Pack: ' + trigger, repository={'full_name': plan['repository']},
                   status='completed', conclusion='success')
        job = dict(id=812, run_id=805, run_attempt=1, head_sha=plan['head_sha'], name='integration',
                   status='completed', conclusion='success')
        jobs = {"total_count": 1, "jobs": [job]}
        commit = dict(sha=plan['head_sha'], tree={'sha': plan['tree_sha']})
        return plan, pin, run, jobs, commit

    def test_only_exact_attempt_and_complete_jobs_correlate(self):
        self.configure()
        plan, pin, run, jobs, commit = self.inputs()
        job = jobs['jobs'][0]
        trigger = plan['trigger_id']
        original = deepcopy((plan, pin, run, jobs, commit))
        matched = actions.match_attempt(plan, pin, run, jobs, commit)
        if matched != {'trigger_id': trigger, 'actions_run_id': 805, 'actions_attempt': 1,
                       'job_ids': {'integration': 812}, 'conclusion': 'success'}:
            self.fail(matched)
        failed = actions.match_attempt(plan, pin, dict(run, conclusion='failure'),
                                       dict(jobs, jobs=[dict(job, conclusion='failure')]), commit)
        if not failed or failed['conclusion'] != 'failure':
            self.fail('Exact completed failure lost')
        self.check_mismatches(original)
        for override in (dict(trigger_id='0' * 64), dict(after_run_id=805), dict(actions_attempt=True),
                         dict(not_before='invalid'), dict(workflow_id=79)):
            if actions.match_attempt(plan, dict(pin, **override), run, jobs, commit):
                self.fail('Stale trigger pin accepted')
        if actions.match_attempt(plan, pin, run, jobs, dict(commit, tree={'sha': 'a' * 40})):
            self.fail('Wrong commit tree accepted')
        if actions.match_attempt(dict(plan, binding_epoch=9), pin, run, jobs, commit):
            self.fail('Stale trigger ID survived scope change')
        if original != (plan, pin, run, jobs, commit) or self.gate()['error'] != 'actions_receipt_required':
            self.fail('Correlation mutated input or granted native authorization')
