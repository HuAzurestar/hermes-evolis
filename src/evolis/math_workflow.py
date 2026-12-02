"""Receipt-driven orchestration for the bundled math-paper workflow."""
import json
import re

from . import builtin_math_paper as paper, github_delivery as gh
from .builtin_collaboration import _context
from .builtin_pipeline import _current_receipt, _text
from .development_delivery import _issue_row
from .math_git_identity import IDENTITY, _public_pair
from .math_pdf_candidate import read_candidate, _read_exact_head, require_proof_ancestor
from .math_role_dispatch import (MAX_ATTEMPTS, dispatch, inspect_attempt, observe_math_role_await,
                                 read_role_reports, verify_completed)
from .multica_intake import _uuid
from .trajectory_multica import record_child_span
from .workspace import WorkspaceError, _git, bound_worktree, github_origin, require_github_origin

ROLES = {f'evolis_math_{role.replace("-", "_")}': role for role in paper.ROLE_ORDER}
REVIEW = paper.REVIEW
STAGES = {**ROLES, REVIEW: 'review'}


class InvalidRoleReport(WorkspaceError):
    """The authenticated report fails its data contract, not an external check."""


def _require_report(ok, message):
    if not ok:
        raise InvalidRoleReport(message)


def _accepted_record(snapshot, task, tool):
    decisions = snapshot['decisions']
    for checkout_index in reversed(range(len(decisions))):
        row = decisions[checkout_index]
        if (row.get('kind'), row.get('task_name'), row.get('action'), row.get('to')) == ('checkout', task, 'success', 'S'):
            for receipt_index in reversed(range(checkout_index)):
                receipt = decisions[receipt_index]
                if (receipt.get('kind') == 'task_tool_finished' and receipt.get('tool_name') == tool
                        and receipt.get('call_id') == row['metadata'].get('call_id')
                        and receipt.get('task_name') == task and receipt.get('claim_id') == row.get('claim_id')
                        and receipt.get('binding_id') == row.get('binding_id')
                        and receipt.get('status') == 'ok' and not (receipt.get('late_after_stop') or receipt.get('late_after_takeover'))):
                    return checkout_index, receipt_index, receipt
            break
    raise WorkspaceError(f'Expected the accepted {task} receipt.')


def _accepted(snapshot, task, tool):
    return _accepted_record(snapshot, task, tool)[2]['result']


def _revisions(snapshot):
    return [r for r in snapshot['decisions'] if r.get('kind') == 'checkout' and r.get('task_name') == 'review'
            and r.get('action') == 'revise' and r.get('to') == 'C']


def _role_results(snapshot, role):
    for row in snapshot['decisions']:
        if (row.get('kind') == 'task_tool_finished' and row.get('task_name') == role
                and ROLES.get(row.get('tool_name')) == role and row.get('status') == 'ok'
                and not (row.get('late_after_stop') or row.get('late_after_takeover'))):
            yield row['result']


def active_attempt(snapshot, role):
    """Current round and authorized attempt, derived from committed history."""
    round_number, attempt = len(_revisions(snapshot)) + 1, 1
    for result in _role_results(snapshot, role):
        if result.get('round_number') == round_number and result.get('state') == 'retry_authorized':
            gh._require(result.get('attempt_number') == attempt < MAX_ATTEMPTS
                        and result.get('next_attempt_number') == attempt + 1,
                        'Invalid math role retry history.')
            attempt += 1
    return round_number, attempt


def validate_role_result(snapshot, role, result):
    """Recheck in the task-tool finish CAS loop before committing an OK receipt."""
    round_number, attempt = active_attempt(snapshot, role)
    gh._require((result.get('round_number'), result.get('attempt_number', 1)) == (round_number, attempt),
                'The role attempt was superseded; use the current dispatch.')
    if result.get('state') == 'retry_authorized':
        gh._require(not any(r.get('ready') is True and r.get('round_number') == round_number
                            and r.get('attempt_number', 1) == attempt for r in _role_results(snapshot, role)),
                    'The current role attempt already has a verified deliverable.')
    if result.get('ready') is True:
        claim = snapshot['control']['claims'][role]['claim_id']
        binding = (snapshot['control'].get('binding') or {}).get('binding_id')
        for row in snapshot['decisions']:
            if (row.get('kind') != 'task_tool_finished' or row.get('status') != 'ok'
                    or row.get('claim_id') != claim or row.get('binding_id') != binding
                    or row.get('task_name') != role or ROLES.get(row.get('tool_name')) != role
                    or row.get('late_after_stop') or row.get('late_after_takeover')):
                continue
            prior = row['result']
            gh._require(prior.get('ready') is not True
                        or (prior.get('round_number'), prior.get('attempt_number', 1)) != (round_number, attempt),
                        f'The role deliverable was already verified; use receipt {row.get("call_id")}.')


def _dispatch_receipt(snapshot, tool, role, claim, call_id):
    receipt = _current_receipt(snapshot, tool, role, claim, call_id)
    gh._require(receipt and receipt.get('ready') is False and _uuid(receipt.get('child_issue_id'))
                and receipt.get('role') == role and receipt.get('state', 'dispatched') == 'dispatched',
                'Use a current dispatch receipt.')
    validate_role_result(snapshot, role, receipt)
    return receipt


def observe_role_await(root, snapshot, target):
    """Observe only the committed active dispatch from this claim; never dispatch or accept."""
    role = target.get('role')
    tool = next((tool for tool, stage in ROLES.items() if stage == role), None)
    if tool is None or not target.get('dispatch_call_id'):
        return None
    claim = (snapshot['control']['claims'].get(role) or {}).get('claim_id')
    if not claim:
        return None
    receipt = _current_receipt(snapshot, tool, role, claim, target['dispatch_call_id'])
    if (not receipt or receipt.get('ready') is not False or not _uuid(receipt.get('child_issue_id'))
            or receipt.get('state', 'dispatched') != 'dispatched'
            or any(k != 'ready' and target.get(k) != v for k, v in receipt.items())):
        return None
    return observe_math_role_await(root, snapshot, role, receipt)


def _handoff(snapshot, role):
    index = paper.ROLE_ORDER.index(role)
    if index:
        previous = paper.ROLE_ORDER[index - 1]
        tool = next(t for t, stage in ROLES.items() if stage == previous)
        handoff = _accepted(snapshot, previous, tool)['deliverable']
    else:
        handoff = {'instruction': 'Work within the bound repository and configured Lean directory.'}
    revisions = _revisions(snapshot)
    if revisions:
        revision = revisions[-1]['metadata']
        handoff = {'previous': handoff, 'revision_reason': revision['reason'], 'prior_pdf': revision['identity']}
    data = json.dumps(handoff, ensure_ascii=False, sort_keys=True)
    return ''.join(c if c.isprintable() else json.dumps(c)[1:-1] for c in data)



def _report_contract(snapshot, role, content):
    """Validate the report data only; dependency/provider reads are separate."""
    _require_report(_text(content, 3000), 'Expected a bounded role JSON report.')
    try:
        report = json.loads(content, object_pairs_hook=paper._unique_json_object)
    except (ValueError, RecursionError) as exc:
        raise InvalidRoleReport('Role report must be a JSON object without duplicate keys.') from exc
    _require_report(isinstance(report, dict), 'Role report must be a JSON object.')
    head = report.get('head_sha')
    _require_report(isinstance(head, str) and paper._HEAD.fullmatch(head), 'Role report requires a complete head SHA.')
    if role == 'lean':
        branch = report.get('branch')
        _require_report(report.keys() == {'head_sha', 'branch', 'lake_exit_code', 'sorry_count', 'proof_summary'}
                    and isinstance(branch, str) and branch.startswith('work-') and len(branch) <= 120
                    and type(report.get('lake_exit_code')) is int and report['lake_exit_code'] == 0
                    and type(report.get('sorry_count')) is int and report['sorry_count'] == 0
                    and _text(report.get('proof_summary'), 900), 'Expected clean Lean build and proof handoff.')
    elif role == 'writer':
        pr = report.get('pr_number')
        _require_report(report.keys() == {'head_sha', 'pr_number'} and type(pr) is int and pr > 0,
                    'Writer must report an exact PR and head.')
        revisions = _revisions(snapshot)
        _require_report(not revisions or revisions[-1]['metadata']['identity']['pr_number'] == pr,
                    'Revision must reuse the same PR.')
    else:
        writer_tool = next(t for t, stage in ROLES.items() if stage == 'writer')
        writer = _accepted(snapshot, 'writer', writer_tool)['deliverable']
        _require_report(report.keys() == {'head_sha', 'pr_number', 'comment_id', 'attachment_id', 'exit_code',
                                      'missing_references', 'serious_warnings', 'page_count'}
                    and all(type(report.get(k)) is int and report[k] == 0 for k in
                            ('exit_code', 'missing_references', 'serious_warnings'))
                    and type(report.get('page_count')) is int and report['page_count'] > 0
                    and all(_uuid(report.get(k)) for k in ('comment_id', 'attachment_id'))
                    and type(report.get('pr_number')) is int and report['pr_number'] == writer['pr_number']
                    and head == writer['head_sha'], 'PDF report must cover the accepted Writer PR/head and a clean build.')
    return report


def _commit_identity(cwd, ref, head):
    _git(cwd, 'fetch', '--no-tags', '--no-recurse-submodules', '--refmap=', 'origin', ref)
    if _git(cwd, 'rev-parse', '--verify', 'FETCH_HEAD^{commit}', local_only=True) != head:
        raise WorkspaceError('The branch moved before the host fetched the exact published role commit.')
    fields = _git(cwd, 'show', '-s', '--no-notes', '--no-show-signature',
                  '--format=%H%x00%an%x00%ae%x00%cn%x00%ce', head, '--', local_only=True).split('\0')
    if len(fields) != 5 or fields[0] != head:
        raise WorkspaceError('Git did not verify the exact published role commit.')
    return dict(zip(('name', 'email'), fields[1:3])), dict(zip(('name', 'email'), fields[3:5]))


def _verify_published_head(cwd, plan, role, branch, head):
    repository = plan['repository'].casefold()
    url, origin = github_origin(cwd)
    gh._require(origin.casefold() == repository, 'The Git origin does not match the bound paper repository.')
    require_github_origin(cwd, url)
    label = 'Lean work branch' if role == 'lean' else 'Writer PR source branch'
    gh._require(isinstance(branch, str) and bool(branch) and branch.isprintable(), f'Expected the {label}.')
    ref = gh._ref(cwd, branch)
    gh._require(gh._remote(cwd, ref) == head,
                f'The reported commit does not match its live {label}.')

    # Use Git's actual commit fields, not GitHub account associations or
    # identity claims in the report. Never copy these fields into a receipt.
    frozen = plan.get(IDENTITY)
    if frozen is not None:
        frozen = _public_pair(frozen)
    for pair in _commit_identity(cwd, ref, head):
        if not all(pair[k].strip() and pair[k].isprintable() for k in ('name', 'email')):
            raise WorkspaceError('The Git commit lacks complete author and committer metadata.')
        if frozen is not None and any(pair[k] != frozen[k] for k in frozen):
            raise WorkspaceError('The published commit does not match the frozen Git author and committer policy.')


def _role_payload(root, snapshot, cwd, plan, role, completed, comment):
    _, command = _context(root, snapshot, cwd, plan['repository'])
    child = {'issue_id': completed['child_issue_id']}
    matches = [row for row in gh._comments(command, cwd, child, '--thread', comment, '--full')
               if row['id'] == comment and row.get('author_type') == 'agent'
               and row.get('author_id') == completed['agent_id'] and row.get('source_task_id') == completed['role_run_id']]
    gh._require(len(matches) == 1, 'Expected the exact authenticated role report on its child issue.')
    report = _report_contract(snapshot, role, matches[0].get('content'))
    head = report['head_sha']
    if role == 'lean':
        _verify_published_head(cwd, plan, role, report['branch'], head)
    elif role == 'writer':
        repository = plan['repository'].casefold()
        pr = _read_exact_head(cwd, {**report, 'repository': repository})
        _verify_published_head(cwd, plan, role, pr['head'].get('ref'), head)
        lean = _accepted(snapshot, 'lean', 'evolis_math_lean')['deliverable']
        require_proof_ancestor(cwd, repository, lean['head_sha'], head)
    else:
        identity = read_candidate(root, snapshot, cwd,
                                  {**report, **{k: plan[k] for k in ('workspace_id', 'issue_id', 'repository')}},
                                  builder_id=completed['agent_id'], builder_run_id=completed['role_run_id'])
        revisions = _revisions(snapshot)
        gh._require(not revisions or identity['attachment_id'] != revisions[-1]['metadata']['identity']['attachment_id'],
                    'A revision requires a new PDF attachment.')
        return {**report, **identity}
    return report


def _inspect_role(root, snapshot, cwd, plan, role, round_number, handoff, receipt, attempt):
    facts, direct, followups = inspect_attempt(root, snapshot, cwd, plan, role, round_number, handoff, receipt,
                                               attempt_number=attempt)
    status = facts['provider_status']
    if status is None:
        return {**facts, 'state': 'awaiting_direct_run'}
    assert direct is not None  # Only an identified direct run has a terminal status.
    reports, runs = [], [direct]
    if status == 'completed' or followups:
        _, command = _context(root, snapshot, cwd, plan['repository'])
        reports, runs = read_role_reports(command, cwd, facts, direct, followups)
    statuses = [run.get('status') for run in runs]
    pending = any(not isinstance(value, str) or value not in gh.REVIEW_TERMINAL for value in statuses)
    for run in runs:
        value = run.get('status')
        if run['id'] != direct['id'] and isinstance(value, str) and value in gh.REVIEW_TERMINAL:
            record_child_span(root, snapshot, role, run)
    candidates = set()
    for report, _ in reports:
        try:
            _report_contract(snapshot, role, report.get('content'))
        except InvalidRoleReport:
            continue
        candidates.add(report['id'])
    if candidates:
        return {**facts, 'state': 'reports_found' if facts['child_done'] else 'awaiting_child_done',
                'report_comment_ids': sorted(candidates)[:20]}
    if pending:
        return {**facts, 'state': 'awaiting_continuation'}
    reason = ('invalid_role_report' if reports else 'missing_role_report') if 'completed' in statuses else 'provider_' + status
    return {**facts, 'state': 'retryable_failure', 'failure_reason': reason}


def _verified_plan(root, snapshot, cwd):
    plan = _accepted(snapshot, 'plan', paper.PLAN)
    live = paper.configured_plan(root, snapshot, cwd)
    gh._require(all(plan.get(k) == v for k, v in live.items()), 'The paper plan changed after acceptance.')
    return plan


def _current_pdf(root, snapshot, cwd, plan):
    pdf = _accepted(snapshot, 'pdf-builder', 'evolis_math_pdf_builder')
    return read_candidate(root, snapshot, cwd, pdf['deliverable'],
                          builder_id=plan['roles']['pdf-builder']['agent_id'],
                          builder_run_id=pdf['role_run_id'])


def review_offer(snapshot, task, claim):
    """Find the latest trusted offer for the current claim, never one supplied by the model."""
    if snapshot['definition']['id'] != paper.WORKFLOW or task != 'review':
        return None, None
    for row in reversed(snapshot['decisions']):
        if (row.get('task_name'), row.get('tool_name'), row.get('kind')) != (task, REVIEW, 'task_tool_finished'):
            continue
        if row.get('result', {}).get('state') != 'in_review':
            continue
        offer = _current_receipt(snapshot, REVIEW, task, claim, row['call_id'])
        if offer and offer.get('evolis_ask'):
            return row['call_id'], offer
    return None, None


def review_result(snapshot, task, claim, identity):
    offer_id, offer = review_offer(snapshot, task, claim)
    if not offer or offer['identity'] != identity:
        return None
    control = snapshot['control']
    binding = control['binding']['binding_id']
    scope = (task, claim, binding, control.get('stop_revision'))
    wait = None
    for row in snapshot['decisions']:
        if tuple(row.get(k) for k in ('task_name', 'claim_id', 'binding_id', 'stop_revision')) != scope:
            continue
        if row.get('kind') == 'interaction_wait' and row.get('pdf_review_offer') == offer_id:
            wait = row['interaction_id']
        if (wait and row.get('kind') == 'interaction_result' and row.get('interaction_id') == wait
                and row.get('pdf_review_offer') == offer_id and row.get('source') in ('hermes', 'evolis_dashboard')):
            return {**row['pdf_review_result'], 'interaction_id': wait}
    return None


def confirm_review(root, snapshot, task, claim, metadata, expected_state):
    """Revalidate the live artifact and the committed answer before Checkout."""
    gh._require(snapshot['definition']['id'] == paper.WORKFLOW and task == 'review',
                'Only the math-paper review task can confirm a PDF decision.')
    got = _current_receipt(snapshot, REVIEW, task, claim, metadata.get('call_id'))
    if not got or got.get('state') != expected_state or not got.get('interaction_id'):
        raise WorkspaceError('Use the current verified human PDF decision receipt.')
    cwd = bound_worktree(snapshot.get('workspace'), None)
    with gh.project_github_scope(snapshot):
        plan = _verified_plan(root, snapshot, cwd)
        paper.require_native_reviewer(root, plan['reviewer_id'])
        identity = paper.review_identity(_current_pdf(root, snapshot, cwd, plan))
        live = review_result(snapshot, task, claim, identity)
    gh._require(got == live, 'The current artifact lacks a matching native PDF decision; request a fresh review.')


def accepted_native_review(snapshot, reviewer_id):
    """Revalidate the native approval at Review Checkout, not at the Landing claim."""
    checkout_index, receipt_index, receipt = _accepted_record(snapshot, 'review', REVIEW)
    review = receipt['result']
    interaction = review.get('interaction_id')
    gh._require(review.get('ready') is True and review.get('state') == 'approved'
                and isinstance(interaction, str) and re.fullmatch(r'[0-9a-f]{32}', interaction),
                'Expected a committed native PDF approval; legacy comments require fresh native review.')

    decisions = snapshot['decisions']
    binding, claim = receipt.get('binding_id'), receipt.get('claim_id')
    gh._require(binding and claim, 'The accepted review has no historical binding or claim.')
    # Recover the execution fence at Checkout from the durable control events.
    # A later stop or takeover does not invalidate an already accepted review.
    generation, stopped = None, False
    for revision, row in enumerate(decisions[:checkout_index], 1):
        kind = row.get('kind')
        if kind == 'run_stop':
            generation, stopped = revision, True
        elif kind == 'run_resume':
            stopped = False
        elif kind == 'run_unblock' or (kind == 'run_abort_wait' and not stopped):
            generation = revision

    historical = {**snapshot, 'decisions': decisions[:checkout_index],
                  'control': {'binding': {'binding_id': binding}, 'stop_revision': generation}}
    offer_id, offer = review_offer(historical, 'review', claim)
    gh._require(not stopped and offer and offer.get('reviewer_id') == reviewer_id
                and offer.get('identity') == review.get('identity'),
                'The accepted review lacks a matching native PDF offer.')

    # Require the offer, wait and answer to precede the accepted tool readback;
    # neither a later event nor a comment can supply the decision retroactively.
    scope = ('review', claim, binding)
    offer_seen = False
    wait = None
    for row in decisions[:receipt_index]:
        if tuple(row.get(k) for k in ('task_name', 'claim_id', 'binding_id')) != scope:
            continue
        if (row.get('kind') == 'task_tool_finished' and row.get('call_id') == offer_id
                and row.get('tool_name') == REVIEW and row.get('status') == 'ok'
                and not (row.get('late_after_stop') or row.get('late_after_takeover'))):
            offer_seen = True
        if not offer_seen or row.get('stop_revision') != generation or row.get('pdf_review_offer') != offer_id:
            continue
        if row.get('kind') == 'interaction_wait':
            wait = row.get('interaction_id')
        elif (wait and row.get('kind') == 'interaction_result' and row.get('interaction_id') == wait
              and row.get('source') in ('hermes', 'evolis_dashboard')):
            if isinstance(verdict := row.get('pdf_review_result'), dict) and {**verdict, 'interaction_id': wait} == review:
                return review
            break
    raise WorkspaceError('The accepted review lacks a matching committed native PDF decision.')


def execute(root, snapshot, cwd, tool, args, authorize):
    gh._require(snapshot['definition']['id'] == paper.WORKFLOW and tool in STAGES,
                'Use the bundled math-paper workflow.')
    plan = _verified_plan(root, snapshot, cwd)
    stage = STAGES[tool]
    if stage == 'review':
        gh._require(not args, 'Use empty arguments for native PDF review.')
        paper.require_native_reviewer(root, plan['reviewer_id'])
        identity = paper.review_identity(_current_pdf(root, snapshot, cwd, plan))
        _enter_review(root, snapshot, cwd, plan, authorize)
        claim = snapshot['control']['claims']['review']['claim_id']
        return (review_result(snapshot, stage, claim, identity)
                or dict(state='in_review', identity=identity, reviewer_id=plan['reviewer_id'],
                        evolis_ask=paper.review_form(identity), ready=False))
    count, attempt = active_attempt(snapshot, stage)
    handoff = _handoff(snapshot, stage)
    current = snapshot['control']['claims'][stage]['claim_id']
    if not args:
        return {**dispatch(root, snapshot, cwd, plan, stage, count, handoff, authorize, attempt_number=attempt),
                'ready': False}
    if args.keys() in ({'dispatch_call_id'}, {'retry_dispatch_call_id'}):
        retry = 'retry_dispatch_call_id' in args
        call_id = args['retry_dispatch_call_id' if retry else 'dispatch_call_id']
        receipt = _dispatch_receipt(snapshot, tool, stage, current, call_id)
        observed = _inspect_role(root, snapshot, cwd, plan, stage, count, handoff, receipt, attempt)
        if not retry:
            if observed['state'] == 'retryable_failure' and attempt == MAX_ATTEMPTS:
                observed['state'] = 'retry_limit_reached'
            return {**observed, 'ready': False}
        gh._require(observed['state'] == 'retryable_failure', 'No verified failure for the current role attempt.')
        gh._require(attempt < MAX_ATTEMPTS, 'The retry limit for this role and round was reached.')
        result = {**observed, 'state': 'retry_authorized', 'ready': False,
                  'superseded_dispatch_call_id': call_id, 'next_attempt_number': attempt + 1}
        validate_role_result(snapshot, stage, result)
        return result
    gh._require(args.keys() == {'dispatch_call_id', 'report_comment_id'} and _uuid(args['report_comment_id']),
                'Supply the current dispatch receipt and exact role report comment ID.')
    receipt = _dispatch_receipt(snapshot, tool, stage, current, args['dispatch_call_id'])
    validate_role_result(snapshot, stage, {'round_number': count, 'attempt_number': attempt, 'ready': True})
    comment = args['report_comment_id']
    completed = verify_completed(root, snapshot, cwd, plan, stage, count, handoff, receipt,
                                 attempt_number=attempt, report_comment_id=comment)
    deliverable = _role_payload(root, snapshot, cwd, plan, stage, completed, comment)
    return {**completed, 'deliverable': deliverable, 'report_comment_id': comment, 'ready': True}


def _enter_review(root, snapshot, cwd, plan, authorize):
    issue, command = _context(root, snapshot, cwd, plan['repository'])
    row = _issue_row(command, cwd, issue)
    if row.get('status') == 'in_review':
        return
    key = f'math-review:{len(_revisions(snapshot)) + 1}'
    gh._require(row.get('status') == 'in_progress', 'Paper parent must be in progress or in review.')
    gh._require(not any(r.get('kind') == 'delivery_write_intent' and r.get('write_key') == key
                        for r in snapshot['decisions']), 'Previous review status write is unconfirmed; no repeat.')
    authorize(reserve=True, write_key=key)
    gh._multica_cli(command, [*command[:-1], 'status', issue['issue_id'], 'in_review', '--no-start', '--output', 'json'],
            'Multica paper review status', cwd)
    gh._require(_issue_row(command, cwd, issue).get('status') == 'in_review',
                'The paper parent review status did not read back.')


def revision(snapshot, task, claim, metadata):
    if snapshot['definition']['id'] != paper.WORKFLOW or task != 'review' or metadata.keys() != {'call_id'}:
        raise WorkspaceError('Use the current verified human revision receipt.')
    got = _current_receipt(snapshot, REVIEW, task, claim, metadata['call_id'])
    if not got or got.get('state') != 'revision_required':
        raise WorkspaceError('Use the current verified human revision receipt.')
    roles = got['restart_roles']
    states = {role: 'P' if i == 0 else 'C' for i, role in enumerate(roles)}
    return {**states, 'review': 'C'}, {'call_id': metadata['call_id'], 'reason': got['reason'],
                                     'identity': got['identity']}
