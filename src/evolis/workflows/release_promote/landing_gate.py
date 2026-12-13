"""Read-only promotion checks bound to the current claim and CI/CD attempt."""

from collections.abc import Callable
from dataclasses import dataclass

from ...connectors.github.release_observer import (  # noqa: TID252 - relocatable Hermes payload
    FIXED_CD,
    READY_CI,
    READY_TITLE,
    select_ready_run,
)

__all__ = ['CandidateCI', 'PromotionStage', 'draft_ci_status', 'fixed_tag_status', 'landing_ci_status', 'ready_ci',
           'ready_pin', 'ready_readback', 'release_wait_result', 'tested_candidate', 'verify_options']


@dataclass(frozen=True)
class PromotionStage:
    root: object
    snapshot: dict
    cwd: object
    authorize: Callable
    plan: dict
    revisions: list
    raw_authorize: Callable


@dataclass(frozen=True)
class CandidateCI:
    cwd: object
    facts: dict
    read: Callable
    check_tree: Callable


def release_wait_result(snapshot, facts, kind, **extra):
    task = 'land-promote'
    control = snapshot.get('control') or {}
    claim = (control.get('claims', {}).get(task) or {}).get('claim_id')
    binding = (control.get('binding') or {}).get('binding_id')
    target = {k: str(facts[k]) for k in ('repository', 'pr_number', 'head_sha', 'base_sha', 'base_branch')}
    return next((row['result'] for row in reversed(snapshot['decisions'])
                 if row['kind'] == 'external_operation_finished' and row.get('provider') == 'promotion-release'
                 and row.get('task_name') == task and row.get('claim_id') == claim
                 and row.get('binding_id') == binding and row.get('stop_revision') == control.get('stop_revision')
                 and all(row['target'].get(k) == v for k, v in {**target, 'kind': kind, **extra}.items())), None)


def draft_ci_status(snapshot, candidate: CandidateCI, tool):
    facts = candidate.facts
    if 'review' in snapshot.get('task_states', {}) and not any(
            row.get('kind') == 'delivery_write_intent' and row.get('tool_name') == tool
            and row.get('write_key') == 'ready:' + facts['head_sha'] for row in snapshot['decisions']):
        readiness = candidate.read(candidate.cwd, facts)
        if readiness.get('status') != 'completed' or readiness.get('conclusion') != 'success':
            return {**facts, 'ready': False, 'state': 'release_ci_pending_or_failed'}
        candidate.check_tree(candidate.cwd, facts, readiness)
    return None


def _ready_reader(facts, checkpoint, identity):
    target = {k: str(facts[k]) for k in ('pr_number', 'head_sha', 'base_sha', 'base_branch')}
    target.update(ready_after=str(checkpoint), **identity)
    return lambda rows: select_ready_run(rows, target)


def ready_pin(facts, checkpoint, run):
    return _ready_reader(facts, checkpoint, {'actions_run_id': str(run['id']),
                                             'actions_attempt': str(run['run_attempt'])})


def ready_ci(snapshot, candidate: CandidateCI, prior, pr, checks):
    facts, cwd = candidate.facts, candidate.cwd
    checkpoint = prior[-1].get('ready_after', 0) if prior else 0
    awaited = (release_wait_result(snapshot, facts, READY_CI, source_id=prior[-1].get('call_id'),
                                   ready_after=str(checkpoint)) if prior else None)
    if awaited and awaited['outcome'] != 'passed':
        return None, {**facts, 'ready': False, 'state': 'release_ci_wait_failed', 'external_readback': awaited}
    selector = _ready_reader(facts, checkpoint, awaited['identity'] if awaited else {}) if prior else None
    run = candidate.read(cwd, facts, ready=selector)
    if awaited:
        pinned = awaited['identity']
        if (str(run.get('id')), str(run.get('run_attempt'))) != (pinned['actions_run_id'], pinned['actions_attempt']):
            return None, {**facts, 'ready': False, 'state': 'release_ci_attempt_changed', 'external_readback': awaited}
    if prior and run.get('id', 0) > checkpoint and (run.get('display_title') != READY_TITLE
            or type(run.get('run_attempt')) is not int or run['run_attempt'] < 1):
        return None, {**facts, 'ready': False, 'state': 'awaiting_ready_release_ci', 'draft': False}
    if (pr.get('draft') is not False or pr.get('mergeable_state') != 'clean' or pr.get('mergeable') is not True
            or run.get('id', 0) <= checkpoint or run.get('status') != 'completed' or run.get('conclusion') != 'success'
            or not checks(cwd, facts, ready_after=checkpoint,
                          ready=ready_pin(facts, checkpoint, run) if prior else None)):
        return None, {**facts, 'ready': False, 'state': 'github_checks_pending_or_blocked', 'draft': pr.get('draft')}
    return run, None


def ready_readback(snapshot, facts, args, pr, ready_blocker):
    if not args and pr.get('state') == 'open' and pr.get('draft') is False:
        if (readback := release_wait_result(snapshot, facts, READY_CI)) and readback['outcome'] != 'passed':
            return {**facts, 'ready': False, 'state': 'release_ci_wait_failed', 'external_readback': readback}
        if ready_blocker(snapshot):
            return {**facts, 'ready': False, 'state': 'awaiting_ready_release_ci', 'draft': False}
    return None


def landing_ci_status(candidate: CandidateCI, pr, run, matches_tree):
    cwd, facts, read_ci = candidate.cwd, candidate.facts, candidate.read
    already_verified = True
    if run is None:
        merged_pr = pr.get('merged') is True
        run = (read_ci(cwd, facts, verify_unlinked=lambda candidate: matches_tree(cwd, facts, candidate))
               if merged_pr else read_ci(cwd, facts))
        already_verified = merged_pr and run.get('pull_requests') == []
    if run.get('status') != 'completed' or run.get('conclusion') != 'success':
        return {**facts, 'ready': False, 'state': 'release_ci_pending_or_failed'}
    if not already_verified:
        candidate.check_tree(cwd, facts, run)
    if pr.get('merged') is not True:
        return {**facts, 'ready': False, 'state': 'authorized_publisher_required'}
    return None


def fixed_tag_status(snapshot, facts, merged, version, fixed):
    cd = release_wait_result(snapshot, facts, FIXED_CD, merge_sha=merged, version=version)
    if cd and (cd['outcome'] != 'passed' or fixed is None):
        return {**facts, 'ready': False, 'state': 'release_cd_wait_failed' if cd['outcome'] != 'passed'
                else 'fixed_tag_missing_after_cd', 'merge_sha': merged, 'external_readback': cd}
    if fixed is None:
        return {**facts, 'ready': False, 'state': 'fixed_tag_pending', 'merge_sha': merged}
    return None


def tested_candidate(stage: PromotionStage, plan, tool, task, identity):
    snapshot, revisions = stage.snapshot, stage.revisions
    head, tree = identity
    control = snapshot['control']
    claim = control['claims'][task]['claim_id']
    binding = control['binding']['binding_id']
    start = revisions[-1][0] + 1 if revisions else 0
    return next((row['result'] for row in reversed(snapshot['decisions'][start:])
                 if row.get('kind') == 'task_tool_finished' and row.get('tool_name') == tool
                 and row.get('task_name') == task and row.get('claim_id') == claim
                 and row.get('binding_id') == binding
                 and row.get('status') == 'ok' and row.get('result', {}).get('state') == 'local_tests_passed'
                 and not (row.get('late_after_stop') or row.get('late_after_takeover'))
                 and all(row['result'].get(key) == plan[key] for key in plan if key not in ('state', 'ready'))
                 and row['result'].get('head_sha') == head and row['result'].get('tree_sha') == tree), None)


def verify_options(args, revisions, require):
    number = args.get('pr_number')
    debugging = args == {'debug': True} and args.get('debug') is True
    publishing = args == {'publish': True} and args.get('publish') is True
    preparing_revision = args == {'revise': True} and args.get('revise') is True
    if revisions:
        require(not args or debugging or publishing or preparing_revision,
                'Use revise=true to get the new branch plan, empty args or debug=true to test, '
                'and publish=true to authorize the revised Draft.')
    if not (revisions and preparing_revision):
        readback = args.keys() == {'pr_number'} and type(number) is int and number > 0
        require(not args or debugging or publishing or readback,
                'Use empty args or debug=true for local verification, publish=true for controlled Draft creation, '
                'or pr_number for readback.')
    return number, debugging, publishing, preparing_revision
