"""Receipt-driven orchestration for the bundled math-paper workflow."""
import json

from . import builtin_math_paper as paper, github_delivery as gh
from .builtin_collaboration import _context
from .builtin_pipeline import _current_receipt, _text
from .development_delivery import _issue_row
from .math_pdf_candidate import read_candidate, _read_exact_head, require_proof_ancestor
from .math_role_dispatch import dispatch, verify_completed
from .multica_intake import _uuid
from .workspace import WorkspaceError, bound_worktree

ROLES = {f'evolis_math_{role.replace("-", "_")}': role for role in paper.ROLE_ORDER}
REVIEW = 'evolis_math_pdf_review'
STAGES = {**ROLES, REVIEW: 'review'}


def _accepted(snapshot, task, tool):
    for row in reversed(snapshot['decisions']):
        if (row.get('kind'), row.get('task_name'), row.get('action'), row.get('to')) == ('checkout', task, 'success', 'S'):
            for receipt in reversed(snapshot['decisions']):
                if (receipt.get('kind') == 'task_tool_finished' and receipt.get('tool_name') == tool
                        and receipt.get('call_id') == row['metadata'].get('call_id')
                        and receipt.get('task_name') == task and receipt.get('claim_id') == row.get('claim_id')
                        and receipt.get('binding_id') == row.get('binding_id')
                        and receipt.get('status') == 'ok' and not (receipt.get('late_after_stop') or receipt.get('late_after_takeover'))):
                    return receipt['result']
            break
    raise WorkspaceError(f'Expected the accepted {task} receipt.')


def _revisions(snapshot):
    return [r for r in snapshot['decisions'] if r.get('kind') == 'checkout' and r.get('task_name') == 'review'
            and r.get('action') == 'revise' and r.get('to') == 'C']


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


def _role_payload(root, snapshot, cwd, plan, role, completed, comment):
    _, command = _context(root, snapshot, cwd, plan['repository'])
    child = {'issue_id': completed['child_issue_id']}
    matches = [row for row in gh._comments(command, cwd, child, '--thread', comment, '--full')
               if row['id'] == comment and row.get('author_type') == 'agent'
               and row.get('author_id') == completed['agent_id'] and row.get('source_task_id') == completed['role_run_id']]
    gh._require(len(matches) == 1 and _text(matches[0].get('content'), 3000),
                'Expected an authenticated JSON report by the original role Run on its child issue.')
    try:
        report = json.loads(matches[0]['content'], object_pairs_hook=paper._unique_json_object)
    except (ValueError, RecursionError) as exc:
        raise WorkspaceError('Role report must be a JSON object without duplicate keys.') from exc
    gh._require(isinstance(report, dict), 'Role report must be a JSON object.')
    head = report.get('head_sha')
    gh._require(isinstance(head, str) and paper._HEAD.fullmatch(head), 'Role report requires a complete head SHA.')
    if role == 'lean':
        branch = report.get('branch')
        gh._require(report.keys() == {'head_sha', 'branch', 'lake_exit_code', 'sorry_count', 'proof_summary'}
                    and isinstance(branch, str) and branch.startswith('work-') and len(branch) <= 120
                    and type(report.get('lake_exit_code')) is int and report['lake_exit_code'] == 0
                    and type(report.get('sorry_count')) is int and report['sorry_count'] == 0
                    and _text(report.get('proof_summary'), 900), 'Expected clean Lean build and proof handoff.')
        gh._require(gh._remote(cwd, gh._ref(cwd, branch)) == head, 'Lean commit does not match its live work branch.')
    elif role == 'writer':
        pr = report.get('pr_number')
        gh._require(report.keys() == {'head_sha', 'pr_number'} and type(pr) is int and pr > 0,
                    'Writer must report an exact PR and head.')
        repository = plan['repository'].casefold()
        _read_exact_head(cwd, {**report, 'repository': repository})
        revisions = _revisions(snapshot)
        gh._require(not revisions or revisions[-1]['metadata']['identity']['pr_number'] == pr,
                    'Revision must reuse the same PR.')
        lean = _accepted(snapshot, 'lean', 'evolis_math_lean')['deliverable']
        require_proof_ancestor(cwd, repository, lean['head_sha'], head)
    else:
        writer_tool = next(t for t, stage in ROLES.items() if stage == 'writer')
        writer = _accepted(snapshot, 'writer', writer_tool)['deliverable']
        gh._require(report.keys() == {'head_sha', 'pr_number', 'comment_id', 'attachment_id', 'exit_code',
                                      'missing_references', 'serious_warnings', 'page_count'}
                    and all(type(report.get(k)) is int and report[k] == 0 for k in
                            ('exit_code', 'missing_references', 'serious_warnings'))
                    and type(report.get('page_count')) is int and report['page_count'] > 0
                    and type(report.get('pr_number')) is int and report['pr_number'] == writer['pr_number']
                    and head == writer['head_sha'], 'PDF report must cover the accepted Writer PR/head and a clean build.')
        identity = read_candidate(root, snapshot, cwd,
                                  {**report, **{k: plan[k] for k in ('workspace_id', 'issue_id', 'repository')}},
                                  builder_id=completed['agent_id'], builder_run_id=completed['role_run_id'])
        revisions = _revisions(snapshot)
        gh._require(not revisions or identity['attachment_id'] != revisions[-1]['metadata']['identity']['attachment_id'],
                    'A revision requires a new PDF attachment.')
        return {**report, **identity}
    return report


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


def confirm_review(root, snapshot, task, claim, metadata, expected_state):
    """A provider reply may be edited or superseded between read and Checkout."""
    gh._require(snapshot['definition']['id'] == paper.WORKFLOW and task == 'review',
                'Only the math-paper review task can confirm a PDF decision.')
    got = _current_receipt(snapshot, REVIEW, task, claim, metadata.get('call_id'))
    if not got or got.get('state') != expected_state or not _uuid(got.get('decision_comment_id')):
        raise WorkspaceError('Use the current verified human PDF decision receipt.')
    cwd = bound_worktree(snapshot.get('workspace'), None)
    plan = _verified_plan(root, snapshot, cwd)
    identity = _current_pdf(root, snapshot, cwd, plan)
    live = paper.read_review(root, snapshot, cwd, identity, reviewer_id=plan['reviewer_id'],
                             decision_comment_id=got['decision_comment_id'])
    gh._require(got == {**live, 'ready': live['state'] == 'approved'},
                'The human PDF decision changed; read the current reply again.')


def execute(root, snapshot, cwd, tool, args, authorize):
    gh._require(snapshot['definition']['id'] == paper.WORKFLOW and tool in STAGES,
                'Use the bundled math-paper workflow.')
    plan = _verified_plan(root, snapshot, cwd)
    stage = STAGES[tool]
    if stage == 'review':
        decision_id = args.get('decision_comment_id')
        gh._require(not args or args.keys() == {'decision_comment_id'} and _uuid(decision_id),
                    'Use empty arguments or one exact human decision comment ID.')
        identity = _current_pdf(root, snapshot, cwd, plan)
        _enter_review(root, snapshot, cwd, plan, authorize)
        result = paper.read_review(root, snapshot, cwd, identity, reviewer_id=plan['reviewer_id'],
                                   decision_comment_id=decision_id)
        return {**result, 'ready': result['state'] == 'approved'}
    count = len(_revisions(snapshot)) + 1
    handoff = _handoff(snapshot, stage)
    current = snapshot['control']['claims'][stage]['claim_id']
    if not args:
        return {**dispatch(root, snapshot, cwd, plan, stage, count, handoff, authorize), 'ready': False}
    gh._require(args.keys() == {'dispatch_call_id', 'report_comment_id'} and _uuid(args['report_comment_id']),
                'Supply the current dispatch receipt and exact role report comment ID.')
    receipt = _current_receipt(snapshot, tool, stage, current, args['dispatch_call_id'])
    gh._require(receipt and receipt.get('ready') is False, 'Use a current dispatch receipt.')
    completed = verify_completed(root, snapshot, cwd, plan, stage, count, handoff, receipt)
    deliverable = _role_payload(root, snapshot, cwd, plan, stage, completed, args['report_comment_id'])
    return {**completed, 'deliverable': deliverable, 'report_comment_id': args['report_comment_id'], 'ready': True}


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
