"""Seven-stage built-in delivery gates. External authority is never inferred from issue prose."""
import json
import re
from tempfile import TemporaryDirectory

from . import github_delivery as gh
from .builtin_development import _checkout_metadata, _matches, _read, legacy_roles, resolve_role, verify_targeted_test
from .development_entry import EVOLIS, WORKFLOWS, configured_origin, workflow_for
from .multica_intake import DETAILS, binding
from .workspace import WorkspaceError, _git, bound_worktree

PREPARE = 'evolis_bundled_prepare'
REVIEW = 'evolis_development_collaborate'
ACCEPT = 'evolis_development_handoff'
LAND = 'evolis_development_confirm_landing'
REPORT = 'evolis_development_report'
STAGES = {PREPARE: 'prepare', REVIEW: 'review', ACCEPT: 'acceptance', LAND: 'landing', REPORT: 'report'}
APPROVE = 'Verified — approve merging this exact head'
DECLINE = 'Do not merge'
BRANCH = re.compile(r'work-[A-Za-z0-9][A-Za-z0-9._-]{0,100}')
RELEASE = re.compile(r'release-\d{14}-[a-f0-9]{3}')


def freeze_scope(root, workflow, repository, issue, release_branch):
    """Capture candidate identity once; never read target selection in a later stage."""
    scope = {'tracker': 'multica' if issue else 'none', 'repository': repository}
    if issue:
        if 'roles' not in issue and (root / 'evolis' / 'multica-roles.json').is_file():
            try:
                issue = {**issue, 'roles': legacy_roles(root, issue['workspace_id'])}
            except WorkspaceError:
                # A legacy mapping for workspace A must not block reading a card in workspace B.
                issue = {**issue, 'roles': {}}
        scope['issue'] = issue
    if workflow != EVOLIS:
        gh._require(release_branch is None, 'A release_branch is only valid for Evolis development.')
        return scope
    if release_branch is not None:
        gh._require(_matches(RELEASE, release_branch), 'Expected a dedicated Evolis release-* branch.')
        scope['release_branch'] = release_branch
    return scope


def enabled(snapshot):
    definition = snapshot.get('definition', {})
    return (definition.get('id') in WORKFLOWS and any(n['id'] == 'report' and REPORT in n['task']['tools']
                                                    for n in definition.get('tasks', ())))


def _ready(snapshot, tool):
    # Select the exact Checkout of the stage, not any historical selection.
    choice = _checkout_metadata(snapshot, STAGES[tool]).get('call_id')
    return next(d['result'] for d in snapshot['decisions'] if d.get('kind') == 'task_tool_finished'
                and d.get('tool_name') == tool and d.get('call_id') == choice)


def _current_receipt(snapshot, tool, task, claim, call_id):
    return next((d['result'] for d in reversed(snapshot['decisions'])
                 if d['kind'] == 'task_tool_finished' and d.get('tool_name') == tool and d.get('status') == 'ok'
                 and d.get('call_id') == call_id and d.get('task_name') == task and d.get('claim_id') == claim
                 and d.get('binding_id') == snapshot['control']['binding']['binding_id']
                 and not (d.get('late_after_stop') or d.get('late_after_takeover'))), None)


def _text(value, limit=4000):
    return isinstance(value, str) and 0 < len(value.strip()) <= limit and len(value) <= limit


def release_target(snapshot, prepared=None):
    """Read the immutable target from creation, an older Prepare, or a Review binding."""
    if snapshot['definition']['id'] != EVOLIS:
        return None
    if target := (snapshot.get('execution_scope') or {}).get('release_branch'):
        return target
    if prepared is None and snapshot['task_states'].get('prepare') == 'S':
        prepared = _ready(snapshot, PREPARE)
    if (prepared and snapshot.get('execution_scope')
            and (target := prepared['policy'].get('base_branch'))):
        return target
    return next((row['release_target'] for row in snapshot['decisions']
                 if row.get('kind') == 'task_tool_finished' and row.get('tool_name') == REVIEW
                 and row.get('status') == 'ok' and 'release_target' in row), None)


def _spec(root, snapshot, cwd, *, preparing, release_branch=None):
    workflow = snapshot['definition']['id']
    frozen = snapshot.get('execution_scope')
    repo = frozen['repository'] if frozen else configured_origin(root)[1]
    url = f'https://github.com/{repo}.git'
    gh._origin(cwd, url)
    gh._require(workflow_for(repo) == workflow, 'The selected workflow does not match the configured repository.')
    if issue := binding(snapshot):
        gh._require(issue.get('repository', '').casefold() == repo.casefold(), 'Issue scope does not match the repository.')
    base, target = 'main', 'main'
    if workflow == EVOLIS:
        base = 'develop'
        if frozen:
            target = release_target(snapshot)
            gh._require(release_branch is None or target in (None, release_branch),
                        'Cannot change this Run’s frozen release target.')
            if preparing:
                gh._require(release_branch is None or target == release_branch,
                            'Bind a new release target in Review, after the work commit exists.')
            target = target or release_branch
        else:
            # Runs created before per-Run scopes retain the old readback path.
            target = None if preparing else _read(root / 'evolis' / f'{EVOLIS}.json').get('release_branch')
        if target is not None or not preparing:
            gh._require(_matches(RELEASE, target), 'Bind this Run’s authorized Evolis release-* target in Review before opening a PR.')
    return {'repository': repo, 'base_branch': target, 'start_branch': base, 'url': url}


def _branch(cwd, facts):
    branch, base = facts['branch'], facts['base_sha']
    gh._require(_git(cwd, 'symbolic-ref', 'HEAD') == gh._ref(cwd, branch) and not
                _git(cwd, 'status', '--porcelain=v1', '--untracked-files=all'), 'Use the clean, prepared Run work branch.')
    _git(cwd, 'merge-base', '--is-ancestor', base, 'HEAD')
    return _git(cwd, 'rev-parse', 'HEAD')


def _approval_form(facts):
    return {'question': f"Have you verified {facts['pr_url']} at head {facts['head_sha']} and do you approve merging it into "
                        f"{facts['policy']['base_branch']} at base {facts['base_sha']}?", 'choices': [DECLINE, APPROVE]}


def pending_approval(snapshot, task, claim):
    if task != 'acceptance' or not enabled(snapshot):
        return None
    bid = snapshot['control']['binding']['binding_id']
    for row in reversed(snapshot['decisions']):
        if (row.get('kind') == 'task_tool_finished' and row.get('tool_name') == ACCEPT and row.get('status') == 'ok'
                and row.get('claim_id') == claim and row.get('binding_id') == bid
                and not (row.get('late_after_stop') or row.get('late_after_takeover'))):
            facts = row['result']
            return (row['call_id'], _approval_form(facts)) if facts.get('ready') else None
    return None


def approval_context(snapshot, task, claim, presentation):
    approval = pending_approval(snapshot, task, claim)
    return approval[0] if approval and presentation == [approval[1]] else None


def current_head(snapshot):
    return _checkout_metadata(snapshot, 'develop')['head_sha']


def configured_reviewer(root, snapshot):
    return resolve_role(root, snapshot, None, {'role': 'reviewer'})['agent_id']


def _pr(snapshot, cwd, spec, prepared, number, *, open_only):
    head = current_head(snapshot)
    branch, base = prepared['branch'], prepared['base_sha']
    gh._require(all(prepared['policy'][k] == spec[k] for k in ('repository', 'start_branch', 'url'))
                and prepared['policy'].get('base_branch') in (None, spec['base_branch'])
                and _branch(cwd, prepared) == head, 'Prepared policy or candidate changed.')
    prior = next((row['result'] for row in snapshot['decisions'] if row.get('kind') == 'task_tool_finished'
                 and row.get('tool_name') == REVIEW and row.get('status') == 'ok' and 'pr_number' in row['result']), None)
    gh._require(prior is None or prior['pr_number'] == number and prior['policy'] == spec,
                'Revision must use the existing PR and target branch.')
    path = f"repos/{spec['repository']}/pulls/{number}"
    pr = gh._gh(cwd, path)
    gh._require(gh._pr(pr, spec, branch, head) == number, 'PR number does not match.')
    if open_only:
        gh._require(pr.get('state') == 'open' and pr.get('merged') is False and pr.get('base', {}).get('sha') == base
                    and gh._remote(cwd, gh._ref(cwd, spec['base_branch'])) == base
                    and gh._remote(cwd, gh._ref(cwd, branch)) == head,
                    'PR must be open with the exact tested head and live base.')
    return path, pr, {'pr_number': number, 'pr_url': f"https://github.com/{spec['repository']}/pull/{number}",
                      'head_sha': head, 'base_sha': base, 'branch': branch, 'policy': spec}


def _child_review(snapshot, facts, operation_id):
    claim = snapshot['control']['claims']['review']['claim_id']
    bid = snapshot['control']['binding']['binding_id']
    row = next((r for r in reversed(snapshot['decisions']) if r.get('kind') == 'await_operation'
                and r.get('task_name') == 'review' and r.get('claim_id') == claim and r.get('binding_id') == bid
                and r.get('operation_id') == operation_id and r.get('status') == 'finished'), {})
    lines = [line.strip() for line in row.get('summary', '').splitlines() if line.strip()]
    ready = (row.get('child_state') == 'SUCCEEDED' and lines.count(f"PASS {facts['head_sha']}") == 1
             and any(x.startswith('Evidence:') and x[9:].strip() for x in lines)
             and not any(x.startswith(('FAIL', 'BLOCKED')) for x in lines))
    return {**facts, 'ready': ready, 'state': 'approved' if ready else 'review_not_approved',
            'review_operation_id': operation_id}


def _read_landing(cwd, workflow, pr, facts):
    merged, base, head = pr.get('merge_commit_sha'), facts['base_sha'], facts['head_sha']
    gh._require(pr.get('state') == 'closed' and pr.get('merged') is True and _matches(gh._OID, merged),
                'Waiting for the authorized operator to merge the approved PR (not closed without merge).')
    with TemporaryDirectory(prefix='evolis-pipeline-landing-') as tmp:
        _git(tmp, 'init', '--quiet', '--bare', '--object-format=sha1')
        url = facts['policy']['url']
        _git(tmp, 'remote', 'add', 'origin', url)
        gh._origin(tmp, url)
        _git(tmp, 'fetch', '--no-tags', 'origin', gh._ref(tmp, facts['policy']['base_branch']))
        tip = _git(tmp, 'rev-parse', 'FETCH_HEAD^{commit}')
        _git(tmp, 'merge-base', '--is-ancestor', merged, tip)
        expected = [[merged, base]] if workflow == EVOLIS else [[merged, base], [merged, base, head]]
        gh._require(_git(tmp, 'rev-list', '--parents', '-1', merged).split() in expected and
                    _git(tmp, 'rev-parse', merged + '^{tree}') == _git(cwd, 'rev-parse', head + '^{tree}'),
                    'Landed tree or parents do not match the approved candidate.')
    return {**facts, 'ready': True, 'merge_sha': merged, 'target_sha': tip}


def execute(root, snapshot, cwd, tool, args, authorize):
    gh._require(enabled(snapshot), 'Use the seven-stage bundled workflow.')
    workflow = snapshot['definition']['id']
    if tool == PREPARE:
        branch = args.get('branch')
        allowed = {'branch', 'release_branch'} if workflow == EVOLIS and snapshot.get('execution_scope') else {'branch'}
        gh._require('branch' in args and args.keys() <= allowed and _matches(BRANCH, branch),
                    'Expected the Run work- branch and optionally its Evolis release target.')
        spec = _spec(root, snapshot, cwd, preparing=True, release_branch=args.get('release_branch'))
        base = gh._remote(cwd, gh._ref(cwd, spec['start_branch']))
        facts = {'ready': True, 'branch': branch, 'base_sha': base, 'policy': spec}
        gh._require(base and _branch(cwd, facts) == base, 'Prepare from the live start ref.')
        if workflow == EVOLIS:
            stable = gh._remote(cwd, gh._ref(cwd, 'main'))
            gh._require(stable, 'Cannot verify stable main has returned to develop.')
            _git(cwd, 'merge-base', '--is-ancestor', stable, base)
        return facts
    prepared = _ready(snapshot, PREPARE)
    if tool == REVIEW and args.keys() == {'release_branch'} and workflow == EVOLIS and snapshot.get('execution_scope'):
        target = args['release_branch']
        gh._require(_matches(RELEASE, target), 'Expected the authorized Evolis release-* target.')
        _spec(root, snapshot, cwd, preparing=False, release_branch=target)
        head = current_head(snapshot)
        gh._require(_branch(cwd, prepared) == head, 'Bind the release target from the exact self-tested work branch.')
        if release_target(snapshot) is None:
            anchor = target.rsplit('-', 1)[1]
            commits = _git(cwd, 'rev-list', '--ancestry-path', f'{prepared["base_sha"]}..{head}').splitlines()
            gh._require(any(commit.startswith(anchor) for commit in commits),
                        'The release target suffix must match a work commit after this Run’s develop baseline.')
        gh._require(gh._remote(cwd, gh._ref(cwd, target)) == prepared['base_sha'],
                    'The release target must exist at this Run’s verified develop baseline.')
        # The dispatcher commits the target with a live claim and revision check.
        return {'ready': False, 'state': 'release_target_bound', 'release_branch': target, 'head_sha': head}
    spec = _spec(root, snapshot, cwd, preparing=False)
    if tool == REVIEW:
        number = args.get('pr_number')
        gh._require(args.keys() <= {'pr_number', 'operation_id'} and type(number) is int and number > 0,
                    'Expected a PR number and optionally the native Hermes review operation_id.')
        _, _, facts = _pr(snapshot, cwd, spec, prepared, number, open_only=True)
        if binding(snapshot):
            gh._require('operation_id' not in args, 'A bound issue must be reviewed in its original Multica thread.')
            from .builtin_collaboration import review
            result = review(root, snapshot, cwd, facts, authorize)
            observed = next((d['result'] for d in reversed(snapshot['decisions'])
                             if d['kind'] == 'external_operation_finished'
                             and d.get('target', {}).get('trigger_comment_id') == result['trigger_comment_id']), None)
            gh._require(observed is None or observed['review_run_id'] == result.get('review_run_id'),
                        'Multica review Run changed after completion.')
            return {**facts, **result}
        if not args.get('operation_id'):
            return {**facts, 'ready': False, 'state': 'hermes_review_required'}
        return _child_review(snapshot, facts, args['operation_id'])
    reviewed = _ready(snapshot, REVIEW)
    path, pr, facts = _pr(snapshot, cwd, spec, prepared, reviewed['pr_number'], open_only=tool == ACCEPT)
    if tool == ACCEPT:
        gh._require(not args, 'Handoff uses the already reviewed PR.')
        return {**facts, 'ready': True, 'clarify': {'questions': [_approval_form(facts)]}}
    accepted = _ready(snapshot, ACCEPT)
    gh._require(all(accepted[k] == v for k, v in facts.items()), 'Requester approval is for a different candidate.')
    if tool == LAND:
        gh._require(not args or args.keys() == {'merge'} and args['merge'] is True,
                    'Use empty args to verify landing or merge=true to request it.')
        if args and pr.get('merged') is not True:
            config = _read(root / 'evolis' / f'{workflow}.json')
            gh._require(config.get('allow_merge') is True and config.get('repository') == spec['repository'],
                        'This Profile is not permitted to merge this repository. Ask the authorized operator.')
            _, current, _ = _pr(snapshot, cwd, spec, prepared, reviewed['pr_number'], open_only=True)
            gh._require(current.get('draft') is False and current.get('mergeable') is True
                        and current.get('mergeable_state') == 'clean', 'PR is Draft or GitHub merge checks are not ready.')
            authorize(reserve=True, write_key='merge:' + facts['head_sha'])
            result = gh._cli(['gh', 'api', '--hostname', 'github.com', '--method', 'PUT', path + '/merge', '--input', '-'],
                             'Exact-head merge', cwd, data=json.dumps({
                                 'sha': facts['head_sha'], 'merge_method': 'squash' if workflow == EVOLIS else 'merge'}))
            gh._require(isinstance(result, dict) and result.get('merged') is True,
                        'Merge unconfirmed. Read back the original PR; do not repeat the write.')
            _, pr, _ = _pr(snapshot, cwd, spec, prepared, reviewed['pr_number'], open_only=False)
        return _read_landing(cwd, workflow, pr, facts)
    gh._require(tool == REPORT and args.keys() == {'summary'} and _text(args['summary']), 'Supply the delivery summary.')
    landed = _ready(snapshot, LAND)
    gh._require(pr.get('merged') is True and pr.get('merge_commit_sha') == landed['merge_sha'],
                'The delivery report requires the verified merge.')
    delivered = {**landed, 'summary': args['summary'], 'ready': True}
    if binding(snapshot):
        from .builtin_collaboration import report
        return {**delivered, **report(root, snapshot, cwd, delivered, authorize)}
    return delivered


def verify_intake(snapshot, task, claim, metadata, _values):
    content = metadata.get('work_content')
    if not _text(content, 16000):
        return ['Checkout must record the work content (brief text is sufficient).']
    issue = binding(snapshot)
    expected = (snapshot.get('execution_scope') or {}).get('issue') or snapshot['control'].get('development_issue')
    if not issue and not expected:
        return [] if 'call_id' not in metadata else ['Do not supply a Multica receipt for direct work content.']
    got = _current_receipt(snapshot, DETAILS, task, claim, metadata.get('call_id'))
    if not issue or not got or any(got.get(k) != issue[k] for k in ('workspace_id', 'issue_id', 'project_id')):
        return ['Bind the original issue and supply its current issue-details receipt.']
    return []


def verify_develop(snapshot, _task, _claim, metadata, values):
    try:
        prepared = _ready(snapshot, PREPARE)
        head = _branch(bound_worktree(snapshot['workspace'], None), prepared)
        report = _read(values['verification_report'])
        if (head != prepared['base_sha'] and head == metadata['head_sha'] == report['head_sha']
                and type(report['exit_code']) is int and report['exit_code'] == 0 and _text(report['command'])):
            return []
    except (WorkspaceError, KeyError, TypeError):
        pass
    return ['Submit passing self-test evidence for the exact committed Run head.']


class StageVerifier:
    def __init__(self, tool):
        self.tool = tool

    def __call__(self, snapshot, task, claim, metadata, values):
        got = _current_receipt(snapshot, self.tool, task, claim, metadata.get('call_id'))
        if not got or got.get('ready') is not True:
            return ['A current ready receipt from the declared stage tool is required.']
        if self.tool != ACCEPT:
            return []
        try:
            plan = _read(values['validation_plan'])
        except (WorkspaceError, KeyError):
            return ['Expected a valid validation_plan JSON file.']
        if (plan.get('head_sha') != got['head_sha'] or plan.get('pr_url') != got['pr_url']
                or not all(_text(plan.get(k)) for k in ('features', 'test_method', 'test_environment'))):
            return ['Validation plan must identify the exact PR/head, features, method and test environment.']
        if 'targeted_test' in values:
            missing = verify_targeted_test(snapshot, task, claim, metadata, values)
            if missing:
                return missing
        approved = [r for r in reversed(snapshot['decisions']) if r.get('kind') == 'clarify_result'
                    and r.get('task_name') == task and r.get('claim_id') == claim
                    and r.get('binding_id') == snapshot['control']['binding']['binding_id']
                    and r.get('stop_revision') == snapshot['control'].get('stop_revision')
                    and metadata['call_id'] in (r.get('development_approval'), r.get('development_declined'))]
        return [] if approved and approved[0].get('development_approval') == metadata['call_id'] else ['Requester approval must come from the exact native verification form.']


ACCEPTANCE = {'evolis.development_intake': verify_intake, 'evolis.development_self_test': verify_develop,
              **{f'evolis.development_stage_{stage}': StageVerifier(tool) for tool, stage in STAGES.items()}}
