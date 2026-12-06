"""Seven-stage built-in delivery gates. External authority is never inferred from issue prose."""
from datetime import datetime
import json
import re
from typing import Any
from urllib.parse import urlencode

try:
    from tomllib import loads as load_toml
except ImportError:  # Python 3.10
    from tomli import loads as load_toml

from ...connectors.github import github_delivery as gh
from . import landing
from .builtin_development import _checkout_metadata, _matches, _read, legacy_roles, resolve_role, verify_targeted_test
from .development_entry import EVOLIS, WORKFLOWS, configured_origin, workflow_for
from ...connectors.multica.multica_intake import DETAILS, binding
from ...connectors.git.workspace import WorkspaceError, _git, bound_worktree, repository_merge_allowed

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
HEAT_VERSION = re.compile(r'((?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*))\.post(\d{14})\+g([a-f0-9]{3})')
BASE_VERSION = re.compile(r'(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)(?:\.(?:0|[1-9]\d*))?')


def freeze_scope(root: Any, workflow: Any, repository: Any, issue: Any, args: Any) -> dict[str, Any]:
    release_branch, review_only = args.get('release_branch'), args.get('review_only', False)
    scope = {'tracker': 'multica' if issue else 'none', 'repository': repository}
    if issue:
        if 'roles' not in issue and (root / 'evolis' / 'multica-roles.json').is_file():
            try:
                issue = {**issue, 'roles': legacy_roles(root, issue['workspace_id'])}
            except WorkspaceError:
                issue = {**issue, 'roles': {}}
        scope['issue'] = issue
    if workflow != EVOLIS:
        gh._require(release_branch is None and 'review_only' not in args, 'Release options require Evolis development.')
        return scope
    gh._require(release_branch is None or _matches(RELEASE, release_branch), 'Expected a dedicated release-* branch.')
    gh._require(isinstance(review_only, bool), 'review_only must be a boolean.')
    return {**scope, 'review_only': review_only, **({'release_branch': release_branch} if release_branch else {})}


def enabled(snapshot):
    definition = snapshot.get('definition', {})
    return (definition.get('id') in WORKFLOWS and any(n['id'] == 'report' and REPORT in n['task']['tools']
                                                    for n in definition.get('tasks', ())))


def _ready(snapshot, tool):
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


def _published(snapshot):
    return next((row['result'] for row in reversed(snapshot['decisions'])
                 if row.get('kind') == 'task_tool_finished' and row.get('tool_name') == REVIEW
                 and row.get('status') == 'ok' and row.get('result', {}).get('state') == 'draft_published'
                 and not (row.get('late_after_stop') or row.get('late_after_takeover'))), None)


def release_target(snapshot, prepared=None):
    """Use the current published round, or a legacy per-Run target binding."""
    if snapshot['definition']['id'] != EVOLIS:
        return None
    if active := _published(snapshot):
        return active['policy']['base_branch']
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
    repo = frozen['repository'] if frozen else (
        _ready(snapshot, PREPARE)['policy']['repository'] if not preparing else configured_origin(root)[1])
    url = f'https://github.com/{repo}.git'
    gh._origin(cwd, url)
    gh._require(workflow_for(repo) == workflow, 'The selected workflow does not match the configured repository.')
    if issue := binding(snapshot):
        gh._require(issue.get('repository', '').casefold() == repo.casefold(), 'Issue scope does not match the repository.')
    base, target = 'main', 'main'
    if workflow == EVOLIS:
        base = 'develop'
        target = release_target(snapshot)
        gh._require(release_branch is None or target in (None, release_branch),
                    'Cannot change this Run’s frozen release target through legacy binding; use publish to replace it.')
        if preparing:
            gh._require(release_branch is None or target == release_branch,
                        'Bind a new release target in Review, after the work commit exists.')
        target = target or release_branch
        if not target and not frozen and not preparing:
            # Read an already verified legacy PR from this Run, not the Profile singleton.
            old = _legacy_review(snapshot)
            target = old['policy']['base_branch'] if old else None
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
    question = (f"Have you verified {facts['pr_url']} at head {facts['head_sha']} and do you approve merging it into "
                f"{facts['policy']['base_branch']} at base {facts['base_sha']}?")
    if 'landing_policy' in facts:
        question += ' ' + landing.approval_summary(facts['landing_policy'])
    return {'question': question, 'choices': [DECLINE, APPROVE]}


def pending_approval(snapshot, task, claim):
    if (task != 'acceptance' or not enabled(snapshot)
            or (snapshot.get('execution_scope') or {}).get('review_only') is True):
        return None
    bid = snapshot['control']['binding']['binding_id']
    for row in reversed(snapshot['decisions']):
        if (row.get('kind') == 'task_tool_finished' and row.get('tool_name') == ACCEPT and row.get('status') == 'ok'
                and row.get('claim_id') == claim and row.get('binding_id') == bid
                and not (row.get('late_after_stop') or row.get('late_after_takeover'))):
            facts = row['result']
            if row.get('dashboard_approval') and (row.get('stop_revision') != snapshot['control'].get('stop_revision')
                    or any(d.get('claim_id') == claim and d.get('binding_id') == bid
                           and row['call_id'] in (d.get('development_approval'), d.get('development_declined'))
                           for d in snapshot['decisions'])):
                return None
            return (row['call_id'], _approval_form(facts)) if facts.get('ready') else None
    return None


def approval_context(snapshot, task, claim, presentation):
    approval = pending_approval(snapshot, task, claim)
    return approval[0] if approval and presentation == [approval[1]] else None


def handoff_approval_answer(snapshot, task, claim, *, include_legacy):
    """Do not issue a second form on an approval or decline continuation."""
    control = snapshot['control']
    binding = control['binding']['binding_id']
    offers = {row['call_id'] for row in snapshot['decisions']
              if row.get('tool_name') == ACCEPT and row.get('kind') == 'task_tool_finished'
              and row.get('status') == 'ok' and row.get('task_name') == task and row.get('claim_id') == claim
              and row.get('binding_id') == binding and (include_legacy or row.get('dashboard_approval'))}
    for row in reversed(snapshot['decisions']):
        if (row.get('kind') not in ('interaction_result', 'clarify_result') or row.get('task_name') != task
                or row.get('claim_id') != claim or row.get('binding_id') != binding
                or row.get('stop_revision') != control.get('stop_revision')):
            continue
        for field, answer in (('development_approval', 'approved'), ('development_declined', 'declined')):
            if row.get(field) in offers:
                return dict(outcome='approval_already_answered', approval_decision=answer, approval_call_id=row[field])
    return None


def current_head(snapshot):
    return _checkout_metadata(snapshot, 'develop')['head_sha']


def configured_reviewer(root, snapshot):
    return resolve_role(root, snapshot, None, {'role': 'reviewer'})['agent_id']


def _reviewed_candidate(snapshot, prepared):
    active = _published(snapshot)
    if active:
        return {**prepared, 'base_sha': active['base_sha'], 'policy': active['policy']}
    return prepared


def _legacy_review(snapshot):
    return next((row['result'] for row in reversed(snapshot['decisions'])
                 if row.get('kind') == 'task_tool_finished' and row.get('tool_name') == REVIEW
                 and row.get('status') == 'ok' and 'pr_number' in row['result']
                 and not (row.get('late_after_stop') or row.get('late_after_takeover'))), None)


def _pr(snapshot, cwd, spec, prepared, number, *, open_only):
    head = current_head(snapshot)
    active = _published(snapshot)
    prepared = _reviewed_candidate(snapshot, prepared)
    branch, base = prepared['branch'], prepared['base_sha']
    gh._require(all(prepared['policy'][k] == spec[k] for k in ('repository', 'start_branch', 'url'))
                and prepared['policy'].get('base_branch') in (None, spec['base_branch'])
                and _branch(cwd, prepared) == head, 'Prepared policy or candidate changed.')
    prior = active or _legacy_review(snapshot)
    gh._require(prior is None or prior['pr_number'] == number and prior['policy'] == spec,
                'Revision must use the existing PR and target branch.')
    gh._require(active is None or active['head_sha'] == head,
                'Publish the revised self-tested head to this Run’s Draft before reviewing it.')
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


def _version(cwd, commit):
    try:
        value = load_toml(_git(cwd, 'show', f'{commit}:pyproject.toml'))['project']['version']
    except (ValueError, KeyError, TypeError) as exc:
        raise WorkspaceError('Expected [project].version in the checked commit.') from exc
    if not isinstance(value, str):
        raise WorkspaceError('Expected a string [project].version in the checked commit.')
    return value


def _reserved(snapshot, tool, key):
    return any(row.get('kind') == 'delivery_write_intent' and row.get('tool_name') == tool
               and row.get('write_key') == key for row in snapshot['decisions'])


def _patch_pr(cwd, path, **fields):
    return gh._cli(['gh', 'api', '--hostname', 'github.com', '--method', 'PATCH', path, '--input', '-'],
                   'GitHub PR update', cwd, data=json.dumps(fields))


def _publish_draft(snapshot, cwd, prepared, args, authorize):
    repository = prepared['policy']['repository']
    gh._require(repository.casefold() == 'huazurestar/hermes-evolis', 'Unexpected Evolis publishing repository.')
    gh._origin(cwd, prepared['policy']['url'])
    branch, initial_base = prepared['branch'], prepared['base_sha']
    head = current_head(snapshot)
    gh._require(_branch(cwd, prepared) == head and _matches(BRANCH, branch),
                'Publish only the exact clean self-tested work candidate.')
    version = _version(cwd, head)
    heat = HEAT_VERSION.fullmatch(version)
    if not heat:
        raise WorkspaceError('Set and commit the hot-test package version before self-testing.')
    batch, stamp, anchor = heat.groups()
    try:
        datetime.strptime(stamp, '%Y%m%d%H%M%S')
    except ValueError as exc:
        raise WorkspaceError('The committed hot-test version has an invalid UTC timestamp.') from exc
    target = f'release-{stamp}-{anchor}'
    prior_target = release_target(snapshot, prepared)
    prior = _published(snapshot) or _legacy_review(snapshot)
    if prior and not prior_target:
        prior_target = prior['policy']['base_branch']
    old_base = prior['base_sha'] if prior else initial_base
    requested_base = args.get('base_sha')
    gh._require('base_sha' not in args or _matches(gh._OID, requested_base), 'Expected a full develop base SHA.')
    develop = gh._ref(cwd, 'develop')
    if target == prior_target:
        base = old_base
        gh._require(requested_base in (None, base), 'Changing the base requires a new hot-test version and target.')
    else:
        base = gh._remote(cwd, develop)
        gh._require(base and requested_base in (None, base), 'Rebaseline from the live develop SHA and test it first.')
        if prior_target:
            gh._require(requested_base == base and base != old_base,
                        'A new target requires explicit base_sha at a newer develop baseline.')
    for ancestor, descendant in ((old_base, base), (base, head)):
        _git(cwd, 'merge-base', '--is-ancestor', ancestor, descendant)
    old_version = _version(cwd, base)
    gh._require(BASE_VERSION.fullmatch(old_version) and batch == (old_version if old_version.count('.') == 2
                                                                 else old_version + '.0'),
                'The package version must keep the target develop batch prefix.')
    anchors = [oid for oid in _git(cwd, 'rev-list', f'{base}..{head}').splitlines()
               if oid != head and oid.startswith(anchor)]
    gh._require(len(anchors) == 1, 'The target suffix must identify one work commit before the versioned head.')

    policy = {**prepared['policy'], 'base_branch': target}
    path = f'repos/{repository}/pulls'
    target_ref, work_ref = gh._ref(cwd, target), gh._ref(cwd, branch)
    replacing = prior if prior and prior_target != target else None
    if replacing:
        old = gh._gh(cwd, f"{path}/{replacing['pr_number']}")
        live_source = gh._remote(cwd, work_ref)
        gh._require(live_source in (replacing['head_sha'], head) and
                    gh._pr(old, replacing['policy'], branch, old.get('head', {}).get('sha')) == replacing['pr_number'] and
                    old.get('head', {}).get('sha') in (replacing['head_sha'], live_source) and
                    old.get('merged') is False and old.get('base', {}).get('sha') == old_base and
                    (old.get('state') == 'closed' or old.get('state') == 'open' and old.get('draft') is True),
                    'The old candidate is no longer an unmerged Run Draft. Preserve it and use the promotion path.')

    remote_base, remote_head = gh._remote(cwd, target_ref), gh._remote(cwd, work_ref)
    refs_key = f'publish-refs:{head}'
    gh._require(remote_head is None or prior is not None or _reserved(snapshot, REVIEW, refs_key),
                'The existing work ref is not bound to this Run; it was not changed.')
    gh._require(remote_base is None or remote_base == base and
                (prior_target == target or _reserved(snapshot, REVIEW, refs_key)),
                'The release ref is occupied or differs from the verified develop baseline; it was not changed.')
    if remote_head is not None and remote_head != head:
        _git(cwd, 'merge-base', '--is-ancestor', remote_head, head)
    if remote_base is None or remote_head != head:
        gh._require(not _reserved(snapshot, REVIEW, refs_key), 'Earlier branch write unconfirmed; no repeat.')
        if prior_target != target:
            gh._require(gh._remote(cwd, develop) == base, 'Develop advanced before publication; rebaseline and retest.')
        push = ['push', '--atomic']
        updates = [f'{head}:{work_ref}'] if remote_head != head else []
        if updates:
            # Ancestry already checked. A concurrent change must not widen it.
            push.append(f'--force-with-lease={work_ref}:{remote_head or ""}')
        if remote_base is None:
            # Empty lease is creation-only even if another writer races the read.
            push.append(f'--force-with-lease={target_ref}:')
            updates.append(f'{base}:{target_ref}')
        authorize(reserve=True, write_key=refs_key)
        _git(cwd, *push, 'origin', *updates)
    gh._require(gh._remote(cwd, target_ref) == base and gh._remote(cwd, work_ref) == head,
                'Could not read back the exact target and source refs.')

    issue = binding(snapshot)
    marker = f'Evolis Run: {snapshot["run_id"]}\nHeat target: {target}\nDevelop base: {base}'
    if issue:
        marker += '\nMultica: ' + issue['issue_id']
    prior_number = prior['pr_number'] if prior and prior_target == target else None
    if prior_number is None:
        rows = gh._gh(cwd, path + '?' + urlencode({'head': repository.split('/')[0] + ':' + branch,
                                                  'base': target, 'state': 'all', 'per_page': 100}))
        gh._require(isinstance(rows, list) and len(rows) <= 1, 'Ambiguous PR lookup; no new Draft created.')
        create_key = f'draft:{target}'
        if rows:
            gh._require(_reserved(snapshot, REVIEW, create_key) and rows[0].get('body') == marker,
                        'A PR already exists without this Run’s Draft reservation.')
            row = rows[0]
        else:
            gh._require(not _reserved(snapshot, REVIEW, create_key), 'Earlier Draft write unconfirmed; no repeat.')
            authorize(reserve=True, write_key=create_key)
            row = gh._gh(cwd, path, body={'title': f"{issue['identifier'] if issue else 'Evolis'}: hot-test candidate",
                                          'head': branch, 'base': target, 'draft': True,
                                          'maintainer_can_modify': False, 'body': marker})
        number = gh._pr(row, policy, branch, head)
    else:
        number = prior_number
    draft = gh._gh(cwd, f'{path}/{number}')
    gh._require(gh._pr(draft, policy, branch, head) == number and draft.get('state') == 'open'
                and draft.get('merged') is False and draft.get('base', {}).get('sha') == base
                and (prior_number is not None or draft.get('draft') is True and draft.get('body') == marker),
                'Could not read back the exact open candidate PR.')
    if replacing:
        old_path = f"{path}/{replacing['pr_number']}"
        old = gh._gh(cwd, old_path)
        expected_old_head = head if old.get('state') == 'open' else old.get('head', {}).get('sha')
        gh._require(expected_old_head in (head, replacing['head_sha']) and
                    gh._pr(old, replacing['policy'], branch, expected_old_head) == replacing['pr_number'] and
                    old.get('merged') is False and old.get('base', {}).get('sha') == old_base,
                    'Old PR identity changed; it was not closed.')
        if old.get('state') == 'open':
            gh._require(old.get('draft') is True, 'Only an unmerged Draft may be retired automatically.')
            authorize(reserve=True, write_key=f"supersede:{replacing['pr_number']}")
            _patch_pr(cwd, old_path, state='closed')
            old = gh._gh(cwd, old_path)
        gh._require(old.get('state') == 'closed' and old.get('merged') is False and
                    gh._pr(old, replacing['policy'], branch, expected_old_head) == replacing['pr_number'],
                    'Old Draft closure unconfirmed.')

    return {'ready': False, 'state': 'draft_published', 'pr_number': number,
            'pr_url': f'https://github.com/{repository}/pull/{number}', 'head_sha': head, 'base_sha': base,
            'branch': branch, 'policy': policy, 'package_version': version, 'planned_tag': f'{batch}.{stamp}.{anchor}',
            'supersedes': {'release_branch': prior_target, 'pr_number': prior['pr_number'] if prior else None,
                           'base_sha': old_base} if prior_target and prior_target != target else None}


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
    policy = facts.get('landing_policy')
    methods = (policy['merge_method'],) if policy else ('squash',) if workflow == EVOLIS else ('merge', 'squash')
    return landing.read_landing(cwd, pr, facts, methods=methods, git=_git)


def _merge_permission(root, workflow, repository):
    # A registry is authoritative as soon as it exists, including a missing or
    # unchecked row. Do not resurrect older authorization in that case.
    grant = repository_merge_allowed(root, repository)
    if grant is not None:
        return grant
    legacy = root / 'evolis' / f'{workflow}.json'
    if not legacy.is_file():
        return False
    config = _read(legacy)
    slug = config.get('repository')
    return isinstance(slug, str) and slug.casefold() == repository.casefold() and config.get('allow_merge') is True


def _release_ci(cwd, facts, *, verify_unlinked=None):
    policy, number = facts['policy'], facts['pr_number']
    repo, head, base = policy['repository'], facts['head_sha'], facts['base_sha']
    query = urlencode({'event': 'pull_request', 'head_sha': head, 'per_page': 50})
    checks = gh._gh(cwd, f'repos/{repo}/actions/workflows/release-ci.yml/runs?{query}')
    gh._require(isinstance(checks, dict) and isinstance(checks.get('workflow_runs'), list),
                'GitHub did not return the Release CI Runs.')
    candidates = sorted((run for run in checks['workflow_runs'] if isinstance(run, dict)
                         and type(run.get('id')) is int and run['id'] > 0
                         and run.get('event') == 'pull_request' and run.get('head_sha') == head),
                        key=lambda run: run['id'], reverse=True)
    for run in candidates:
        if any(pr.get('number') == number
                and pr.get('head', {}).get('sha') == head
                and pr.get('base', {}).get('sha') == base
                and pr.get('base', {}).get('ref') == policy['base_branch']
                for pr in run.get('pull_requests', [])):
            return run
    if verify_unlinked is not None:
        for run in candidates:
            if (run.get('pull_requests') == [] and run.get('status') == 'completed'
                    and run.get('conclusion') == 'success' and verify_unlinked(run)):
                return run
    return {}


def _evolis_checks(cwd, facts, *, ready_after):
    run = _release_ci(cwd, facts)
    if (run.get('id', 0) <= ready_after or run.get('status') != 'completed' or run.get('conclusion') != 'success'):
        return False
    repo, number, head = facts['policy']['repository'], facts['pr_number'], facts['head_sha']
    actor = gh._gh(cwd, 'user')
    login = actor.get('login') if isinstance(actor, dict) else None
    if not isinstance(login, str) or not login:
        raise WorkspaceError('Could not verify the authenticated GitHub merge actor.')
    if login.casefold() != repo.partition('/')[0].casefold():
        # A platform may not enforce the project's actor-specific rule on all
        # repository plans. For non-owner merges require a current approval.
        path = f'repos/{repo}/pulls/{number}'
        pr = gh._gh(cwd, path)
        author = pr.get('user', {}).get('login')
        reviews = gh._gh(cwd, path + '/reviews?per_page=100')
        gh._require(isinstance(author, str) and author and isinstance(reviews, list) and len(reviews) < 100,
                    'Could not verify non-author GitHub approval; use authorized manual landing.')
        decisions = {}
        for review in reviews:
            reviewer = (review.get('user') or {}).get('login')
            if isinstance(reviewer, str) and review.get('state') in ('APPROVED', 'CHANGES_REQUESTED', 'DISMISSED'):
                decisions[reviewer.casefold()] = review
        if not any(reviewer != author.casefold() and row.get('state') == 'APPROVED' and row.get('commit_id') == head
                   for reviewer, row in decisions.items()):
            return False
    return True


def execute(root, snapshot, cwd, tool, args, authorize, *, request_maintainer=None):
    gh._require(tool != ACCEPT or (snapshot.get('execution_scope') or {}).get('review_only') is not True, 'Review only.')
    with gh.project_github_scope(snapshot):
        return _execute(root, snapshot, cwd, tool, args, authorize, request_maintainer=request_maintainer)


def _execute(root, snapshot, cwd, tool, args, authorize, *, request_maintainer=None):
    gh._require(enabled(snapshot), 'Use the seven-stage bundled workflow.')
    workflow = snapshot['definition']['id']
    if tool == PREPARE:
        branch = args.get('branch')
        allowed = {'branch', 'release_branch'} if workflow == EVOLIS and snapshot.get('execution_scope') else {'branch'}
        gh._require('branch' in args and args.keys() <= allowed and _matches(BRANCH, branch),
                    'Expected the Run work- branch and optionally its Evolis release target.')
        spec = _spec(root, snapshot, cwd, preparing=True, release_branch=args.get('release_branch'))
        landing.verify_prepare_method(cwd, snapshot, spec['repository'], heat_test=workflow == EVOLIS)
        base = gh._remote(cwd, gh._ref(cwd, spec['start_branch']))
        facts = {'ready': True, 'branch': branch, 'base_sha': base, 'policy': spec}
        gh._require(base and _branch(cwd, facts) == base, 'Prepare from the live start ref.')
        if workflow == EVOLIS:
            stable = gh._remote(cwd, gh._ref(cwd, 'main'))
            gh._require(stable, 'Cannot verify stable main has returned to develop.')
            _git(cwd, 'merge-base', '--is-ancestor', stable, base)
        return facts
    prepared = _ready(snapshot, PREPARE)
    if tool == REVIEW and args.get('publish') is True and args.keys() <= {'publish', 'base_sha'} and workflow == EVOLIS:
        return _publish_draft(snapshot, cwd, prepared, args, authorize)
    if tool == REVIEW and args.keys() == {'release_branch'} and workflow == EVOLIS:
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
            # The shared selector checks the observed run against the scoped
            # history without treating a failed observation as an immutable pin.
            return {**facts, **review(root, snapshot, cwd, facts, authorize)}
        if not args.get('operation_id'):
            return {**facts, 'ready': False, 'state': 'hermes_review_required'}
        return _child_review(snapshot, facts, args['operation_id'])
    reviewed = _ready(snapshot, REVIEW)
    path, pr, facts = _pr(snapshot, cwd, spec, prepared, reviewed['pr_number'], open_only=tool == ACCEPT)
    policy = landing.development_policy(snapshot, heat_test=workflow == EVOLIS)
    if policy is not None:
        facts['landing_policy'] = policy
    if tool == ACCEPT:
        dashboard = workflow == EVOLIS and args.keys() == {'request_approval'} and args['request_approval'] is True
        gh._require(not args or dashboard, 'Handoff uses the already reviewed PR; Evolis accepts request_approval=true for Dashboard.')
        landing.validate_candidate(cwd, facts, policy['merge_method'] if policy else None)
        if dashboard:
            gh._require(reviewed.get('ready') is True
                        and all(reviewed.get(k) == facts[k] for k in ('pr_number', 'head_sha', 'base_sha', 'policy')),
                        'Dashboard approval requires Review Checkout for the exact live candidate.')
            ci = _release_ci(cwd, facts)
            gh._require(ci.get('status') == 'completed' and ci.get('conclusion') == 'success',
                        'Dashboard approval requires passing Release CI for this exact PR, head, base and target.')
            return {**facts, 'ready': True}
        return {**facts, 'ready': True, 'clarify': {'questions': [_approval_form(facts)]}}
    accepted = _ready(snapshot, ACCEPT)
    gh._require(all(accepted.get(k) == v for k, v in facts.items()) and accepted.get('landing_policy') == policy,
                'Requester approval is for a different candidate or landing policy.')
    if tool == LAND:
        ready_only = args == {'retry_ready': True} and args.get('retry_ready') is True
        gh._require(not args or args.keys() == {'merge'} and args['merge'] is True or ready_only and workflow == EVOLIS,
                    'Use empty args to verify landing, merge=true to request it, or retry_ready=true for an operator Ready request.')
        if not args and pr.get('state') == 'open' and pr.get('draft') is False and landing.ready_blocker(snapshot):
            _pr(snapshot, cwd, spec, prepared, reviewed['pr_number'], open_only=True)
            mode = (policy or {}).get('landing_mode', 'direct')
            return {**facts, 'ready': False, 'state': ('manual_landing_required' if mode == 'manual'
                                                      else 'github_checks_pending_or_blocked'), 'draft': False}
        if ready_only:
            gh._require(landing.ready_wait(snapshot)[1] and pr.get('merged') is not True
                        and (policy is None or policy['landing_mode'] != 'multica'),
                        'No current operator request for local Ready.')
        if (pr.get('state') == 'open' and pr.get('merged') is False and policy
                and policy['landing_mode'] == 'multica'
                and _reserved(snapshot, LAND, 'multica-maintainer:' + facts['head_sha'])):
            _pr(snapshot, cwd, spec, prepared, reviewed['pr_number'], open_only=True)
            return {**facts, 'ready': False, 'state': 'maintainer_landing_unverified'}
        if args and pr.get('merged') is not True:
            def read_open():
                return _pr(snapshot, cwd, spec, prepared, reviewed['pr_number'], open_only=True)[1]

            if policy and policy['landing_mode'] == 'multica':
                if request_maintainer is None or not binding(snapshot):
                    raise WorkspaceError('Maintainer landing is unavailable on this Run; no local write was attempted.')

                read_open()
                landing.validate_candidate(cwd, facts, policy['merge_method'])
                pending = request_maintainer(root, snapshot, cwd, facts, policy, authorize)
                # A provider response can never become a ready Landing receipt.
                return {**pending, **facts, 'ready': False}
            local_policy = policy or {'landing_mode': 'direct', 'auto_ready_on_approve': workflow == EVOLIS,
                                      'merge_method': 'squash' if workflow == EVOLIS else 'merge'}
            checks = ({'release_checkpoint': lambda: _release_ci(cwd, facts).get('id', 0),
                       'release_checks': lambda after: _evolis_checks(cwd, facts, ready_after=after)}
                      if workflow == EVOLIS else {})
            pending = landing.execute_local(cwd, path, facts, local_policy, snapshot=snapshot, tool=LAND,
                                            read_open=read_open, authorize=authorize,
                                            merge_allowed=lambda: _merge_permission(root, workflow, spec['repository']),
                                            retry_transition=workflow == EVOLIS,
                                            ready_only=ready_only,
                                            **checks)
            if pending is not None:
                return pending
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
        workspace = snapshot['workspace']
        cwd = bound_worktree(workspace, None)
        if snapshot['definition']['id'] == 'local-git-workspace':
            base = workspace['base_sha']
            gh._require(workspace.get('repository_kind') == 'local'
                        and _git(cwd, 'rev-parse', '--abbrev-ref', 'HEAD', local_only=True) == 'HEAD'
                        and not _git(cwd, 'status', '--porcelain=v1', '--untracked-files=all', local_only=True),
                        'Use the clean detached local Run worktree.')
            _git(cwd, 'merge-base', '--is-ancestor', base, 'HEAD', local_only=True)
            head = _git(cwd, 'rev-parse', 'HEAD', local_only=True)
        else:
            prepared = _ready(snapshot, PREPARE)
            base = prepared['base_sha']
            head = _branch(cwd, prepared)
        report = _read(values['verification_report'])
        if (head != base and head == metadata['head_sha'] == report['head_sha']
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
        approved = [r for r in reversed(snapshot['decisions']) if r.get('kind') in ('interaction_result', 'clarify_result')
                    and r.get('task_name') == task and r.get('claim_id') == claim
                    and r.get('binding_id') == snapshot['control']['binding']['binding_id']
                    and r.get('stop_revision') == snapshot['control'].get('stop_revision')
                    and metadata['call_id'] in (r.get('development_approval'), r.get('development_declined'))]
        return [] if approved and approved[0].get('development_approval') == metadata['call_id'] else ['Requester approval must come from the exact native verification form.']


ACCEPTANCE = {'evolis.development_intake': verify_intake, 'evolis.development_self_test': verify_develop,
              **{f'evolis.development_stage_{stage}': StageVerifier(tool) for tool, stage in STAGES.items()}}
