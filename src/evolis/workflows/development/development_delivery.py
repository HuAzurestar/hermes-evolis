"""Scoped Multica → GitHub development delivery, separate from smoke workflows."""

from datetime import datetime, timezone
import json
from pathlib import Path
import re
from urllib.parse import urlencode

from ...connectors.github import github_delivery as gh
from ...connectors.multica.multica_intake import _repo, _settings as multica_settings, _uuid, binding
from ...connectors.git.workspace import WorkspaceError, _git

WORKFLOW = 'multica-github-development'
ACCEPT = 'evolis_development_accept_issue'
PREPARE = 'evolis_development_prepare'
PUBLISH = 'evolis_development_publish'
UPDATE = 'evolis_development_update_pr'
CLEANUP = 'evolis_development_cleanup'
CLOSE = 'evolis_development_close_issue'
TASKS = {ACCEPT: 'intake', PREPARE: 'prepare', gh.CANDIDATE: 'develop', PUBLISH: 'publish',
         gh.REQUEST: 'review', gh.REVIEW: 'review', UPDATE: 'review', CLEANUP: 'cleanup', CLOSE: 'close'}
TOOLS = frozenset({ACCEPT, PREPARE, PUBLISH, UPDATE, CLEANUP, CLOSE})
require = gh._require


def _journal(snapshot, tool, key):
    return any(d['kind'] == 'delivery_write_intent' and d.get('tool_name') == tool
               and d.get('write_key') == key for d in snapshot['decisions'])


def _once(snapshot, tool, key, authorize, operation):
    require(not _journal(snapshot, tool, key),
            'Earlier write is unconfirmed. Read back the original target; no repeat.')
    authorize(reserve=True, write_key=key)
    return operation()


def _comment_once(snapshot, tool, key, command, cwd, issue, body, authorize):
    rows = gh._comments(command, cwd, issue, '--full')
    found = [r['id'] for r in rows if r.get('content') == body and r.get('parent_id') is None]
    require(len(found) <= 1, 'Ambiguous Multica comment marker; no repeat.')
    if found:
        require(_journal(snapshot, tool, key), 'An unowned Multica comment already uses the Run marker.')
        return found[0]
    written = _once(snapshot, tool, key, authorize, lambda: gh._multica_cli(
        command, [*command, 'add', issue['issue_id'], '--content-stdin', '--output', 'json'],
        'Multica comment write', cwd, data=body))
    require(isinstance(written, dict) and _uuid(written.get('id')), 'Multica comment returned no ID.')
    trigger = written['id']
    rows = gh._comments(command, cwd, issue, '--thread', trigger, '--full')
    require(len([r for r in rows if r['id'] == trigger and r.get('content') == body]) == 1,
            'Multica comment write could not be read back.')
    return trigger


def _policy(root, issue):
    try:
        p = json.loads((root / 'evolis/development-delivery.json').read_text(encoding='utf-8-sig'))
    except (OSError, ValueError) as exc:
        raise WorkspaceError('Missing or invalid Profile evolis/development-delivery.json.') from exc
    keys = {'repository', 'base_branch', 'workspace_id', 'issue_id', 'assignee_id', 'reviewer_id',
            'intake_from', 'active_status', 'review_status', 'done_status', 'allow_reviewer_merge'}
    require(isinstance(p, dict) and p.keys() == keys and _repo(p['repository']) and
            all(_uuid(p[k]) for k in ('workspace_id', 'issue_id', 'assignee_id', 'reviewer_id')) and
            p['assignee_id'] != p['reviewer_id'] and p['allow_reviewer_merge'] is True and
            isinstance(p['base_branch'], str) and gh._BRANCH.fullmatch(p['base_branch']) and
            not p['base_branch'].startswith(('work-evolis-', 'evolis/runs/')), 'Invalid development delivery policy.')
    status = lambda x: isinstance(x, str) and re.fullmatch(r'[a-z][a-z0-9_-]{0,63}', x)
    require(isinstance(p['intake_from'], list) and p['intake_from'] and all(status(x) for x in p['intake_from']) and
            all(status(p[k]) for k in ('active_status', 'review_status', 'done_status')) and
            len({p['active_status'], p['review_status'], p['done_status']}) == 3 and
            not set(p['intake_from']).intersection({p['review_status'], p['done_status']}), 'Invalid status policy.')
    require(issue and all(p[k] == issue.get(k) for k in ('repository', 'workspace_id', 'issue_id')),
            'The policy does not authorize this bound Multica issue and repository.')
    return p


def _context(root, snapshot, cwd, *, pin=True):
    issue = binding(snapshot)
    p = _policy(root, issue)
    url = f'https://github.com/{p["repository"]}.git'
    gh._origin(cwd, url)
    mc = gh._multica(root, cwd, issue)
    _, command = multica_settings(root)
    require('--server-url' in command and '--profile' in command,
            'An explicit Multica server and CLI Profile are required.')
    connection = gh.sha256(json.dumps(command, ensure_ascii=True).encode('ascii')).hexdigest()
    if pin:
        accepted = gh._receipt(snapshot, ACCEPT, accepted=True)
        require(accepted['policy'] == p and accepted['connection'] == connection,
                'Development delivery scope changed after intake.')
    return issue, p, url, mc, connection


def _issue_row(command, cwd, issue):
    row = gh._multica_cli(command, [*command[:-1], 'get', issue['issue_id'], '--output', 'json'],
                          'Multica issue read', cwd)
    if isinstance(row, dict) and 'issue' in row:
        row = row['issue']
    require(isinstance(row, dict) and row.get('id') == issue['issue_id'] and
            row.get('workspace_id') == issue['workspace_id'] and 'project_id' in row and
            row['project_id'] == issue['project_id'], 'Multica issue identity changed.')
    return row


def _update_issue(snapshot, tool, key, command, cwd, issue, expect, flags, allowed, authorize):
    row = _issue_row(command, cwd, issue)
    if not all(row.get(k) == v for k, v in expect.items()):
        require(allowed(row), 'Multica issue has a conflicting status or owner. No update.')
        _once(snapshot, tool, key, authorize, lambda: gh._multica_cli(
            command, [*command[:-1], 'update', issue['issue_id'], *flags, '--no-start', '--output', 'json'],
            'Multica issue update', cwd))
        row = _issue_row(command, cwd, issue)
    require(all(row.get(k) == v for k, v in expect.items()), 'Multica update could not be read back.')
    return row


def _clean(cwd, *, ignored=False):
    return not _git(cwd, 'status', '--porcelain=v1', '--untracked-files=all', '--ignore-submodules=none',
                    *(['--ignored'] if ignored else []))


def _name(snapshot, issue):
    require(re.fullmatch(r'[A-Za-z0-9]+-[0-9]+', issue['identifier']), 'Issue key is not portable as a branch name.')
    stamp = datetime.fromisoformat(snapshot['created_at']).astimezone(timezone.utc).strftime('%Y%m%d%H%M%S')
    return f'work-evolis-{issue["identifier"]}-{stamp}'


def _local_ref(cwd, ref):
    text = _git(cwd, 'for-each-ref', '--format=%(refname)\t%(objectname)', ref)
    return next((line.split('\t')[1] for line in text.splitlines() if line.startswith(ref + '\t')), None)


def _candidate(cwd, head, branch, base):
    require(isinstance(head, str) and gh._OID.fullmatch(head) and head != base and
            _git(cwd, 'rev-parse', 'HEAD') == head and _git(cwd, 'symbolic-ref', 'HEAD') == 'refs/heads/' + branch and
            _clean(cwd), 'Expected the exact commit on this Run’s clean development branch.')
    _git(cwd, 'merge-base', '--is-ancestor', base, head)
    _git(cwd, 'diff', '--check', base, head)
    require(_git(cwd, 'diff', '--name-only', base, head), 'The candidate has no changes.')


def _pr_info(cwd, policy, snapshot, issue, prepared, head, authorize):
    repo, branch = policy['repository'], prepared['branch']
    path = f'repos/{repo}/pulls'
    marker = f'Evolis Run: {snapshot["run_id"]}\nMultica: {issue["issue_id"]}'
    rows = gh._gh(cwd, path + '?' + urlencode({'state': 'all', 'head': repo.split('/')[0] + ':' + branch,
                                               'base': policy['base_branch'], 'per_page': 100}))
    require(isinstance(rows, list) and len(rows) <= 1, 'GitHub PR lookup is ambiguous.')
    require(gh._remote(cwd, gh._ref(cwd, policy['base_branch'])) == prepared['base_sha'] and
            gh._remote(cwd, gh._ref(cwd, branch)) == head, 'Base or head drifted before PR publication.')
    if not rows:
        created = _once(snapshot, PUBLISH, 'create-pr', authorize, lambda: gh._gh(cwd, path, body={
            'title': f'{issue["identifier"]}: Evolis development', 'draft': False, 'base': policy['base_branch'],
            'head': branch, 'maintainer_can_modify': False, 'body': marker}))
        rows = [created]
    else:
        require(_journal(snapshot, PUBLISH, 'create-pr'), 'PR was not created by this Run.')
    number = gh._pr(rows[0], policy, branch, head)
    read = gh._gh(cwd, f'{path}/{number}')

    require(gh._pr(read, policy, branch, head) == number and read.get('state') == 'open' and
            read.get('draft') is False and
            isinstance(read.get('body'), str) and read['body'].strip() == marker and
            gh._remote(cwd, gh._ref(cwd, policy['base_branch'])) == prepared['base_sha'], 'Exact open PR not verified.')
    return {'ready': True, 'pr_number': number, 'pr_url': f'https://github.com/{repo}/pull/{number}',
            'head_sha': head, 'base_sha': prepared['base_sha']}


def _published(snapshot):
    try:
        return gh._receipt(snapshot, UPDATE)
    except WorkspaceError:
        return gh._receipt(snapshot, PUBLISH, accepted=True)


def _review_round(root, snapshot, cwd, tool, authorize, facts, prepared):
    from ...connectors.multica.trajectory_multica import record_child_span
    issue, policy, url, command, _ = facts
    published = _published(snapshot)
    head, base, number = (published[k] for k in ('head_sha', 'base_sha', 'pr_number'))
    branch, reviewer = prepared['branch'], policy['reviewer_id']
    live = gh._gh(cwd, f'repos/{policy["repository"]}/pulls/{number}')
    require(gh._pr(live, policy, branch, head) == number, 'PR identity changed.')
    current_base = gh._remote(cwd, gh._ref(cwd, policy['base_branch']))
    if live.get('merged') is not True:
        require(live.get('state') == 'open' and live.get('draft') is False and
                current_base and (tool != gh.REQUEST or current_base == base) and
                gh._remote(cwd, gh._ref(cwd, branch)) == head, 'PR or branch no longer matches this review round.')
    request = (f'[@Reviewer](mention://agent/{reviewer})\nEvolis-Run: {snapshot["run_id"]}\n'
               f'{published["pr_url"]}\nHead: {head}\nBase: {base}\n'
               'Review this exact PR/head independently. Do not change files, branches, or the issue. '
               'If changes are needed, reply directly with `CHANGES_REQUESTED <full head SHA>` and actionable items. '
               'If base moved, reply `BASE_CHANGED <full head SHA>` and the observed base. '
               'If approval, checks or permissions do not permit a merge, reply `BLOCKED <full head SHA>` '
               'with the exact reason. If approved, use normal GitHub checks/required reviews and merge with '
               'merge-commit strategy and exact-head protection. Before merging re-read live base and head; '
               'do not bypass checks, force or delete branches. Reply directly after GitHub verifies merge '
               f'with `MERGED {head} <full merge SHA>` and a separate `Evidence: ...` line. Queueing is not merge.')
    pinned_id = None
    if tool == gh.REQUEST:
        require(live.get('merged') is not True, 'PR already merged; reconcile the original review receipt.')
        _update_issue(snapshot, tool, 'mark-review', command, cwd, issue,
                      {'status': policy['review_status'], 'assignee_id': policy['assignee_id']},
                      ['--status', policy['review_status']],
                      lambda r: r.get('status') == policy['active_status']
                                and r.get('assignee_id') == policy['assignee_id'], authorize)
        trigger = _comment_once(snapshot, tool, 'request:'+head, command, cwd, issue, request, authorize)
    else:
        prior = gh._receipt(snapshot, gh.REQUEST, allow_pending=True)
        require(prior['head_sha'] == head, 'The current candidate needs its own review request.')
        trigger = prior['trigger_comment_id']
        pinned_id = gh._review_pin(snapshot, trigger, head, fallback=prior.get('review_run_id'))
    rows = gh._comments(command, cwd, issue, '--thread', trigger, '--full')
    require(len([r for r in rows if r['id'] == trigger and r.get('content') == request]) == 1,
            'Original review thread was not verified.')
    matches = gh._review_runs(command, cwd, issue, trigger, reviewer)
    result = {'trigger_comment_id': trigger, 'head_sha': head}
    state, selected = gh._select_review_run(matches, pinned_id=pinned_id)
    if selected is None:
        return {**result, 'ready': False, 'state': state}
    review_id, status = selected['id'], selected['status']
    record_child_span(root, snapshot, 'review', selected)
    result.update(review_run_id=review_id, review_status=status)
    if tool == gh.REQUEST:
        if status in gh.REVIEW_ACTIVE or status == 'completed':
            return {**result, 'ready': True}
        return {**result, 'ready': False, 'state': 'review_not_successful'}
    if status != 'completed':
        return {**result, 'ready': False,
                'state': 'review_in_progress' if status in gh.REVIEW_ACTIVE else 'review_not_successful'}
    replies = [r for r in rows if r.get('parent_id') == trigger and r.get('author_type') == 'agent' and
               r.get('author_id') == reviewer and r.get('source_task_id') == review_id]
    if len(replies) != 1 or not isinstance(text := replies[0].get('content'), str) or len(text) > 24000:
        return {**result, 'ready': False, 'state': 'review_reply_missing_or_ambiguous'}
    line, _, detail = text.strip().partition('\n')
    result['reply_comment_id'] = replies[0]['id']
    statuses = {f'CHANGES_REQUESTED {head}': 'changes_requested', f'BLOCKED {head}': 'blocked'}
    if current_base != base and live.get('merged') is not True:
        statuses[f'BASE_CHANGED {head}'] = 'base_changed'
    if (state := statuses.get(line.strip())) and detail.strip():
        return {**result, 'ready': False, 'state': state, 'transient_review_feedback': detail.strip()}
    verdict = re.fullmatch(r'MERGED '+head+r' ([0-9a-f]{40})', line.strip())
    if not verdict or not any(r.strip().startswith('Evidence:') and r.strip()[9:].strip() for r in detail.splitlines()):
        return {**result, 'ready': False, 'state': 'unverified_review_verdict'}
    landed = gh._landing(cwd, policy, branch, published, {'base_sha': base}, url)
    require(landed['ready'] and landed['merge_sha'] == verdict[1],
            'Reviewer report does not match the actual GitHub merge.')
    return {**result, **landed, 'reviewer_id': reviewer}


def execute(root, snapshot, cwd, tool, args, authorize):
    expected = {'head_sha'} if tool in (gh.CANDIDATE, UPDATE) else set()
    require(tool in TASKS and set(args) == expected, 'Unexpected development tool arguments.')
    facts = _context(root, snapshot, cwd, pin=tool != ACCEPT)
    issue, policy, url, command, connection = facts
    assert issue is not None
    issues = issue['issue_id']
    assignee = policy['assignee_id']
    branch = _name(snapshot, issue)
    ref = gh._ref(cwd, branch)
    base_ref = gh._ref(cwd, policy['base_branch'])
    if tool == ACCEPT:
        require(gh._remote(cwd, base_ref) is not None, 'The explicitly configured GitHub target does not exist.')
        if not _journal(snapshot, tool, 'assign') and not _journal(snapshot, tool, 'start-comment'):
            agent = gh._multica_cli(command, [*command[:-2], 'agent', 'get', policy['reviewer_id'], '--output', 'json'],
                                    'Multica reviewer identity read', cwd)
            if isinstance(agent, dict) and 'agent' in agent:
                agent = agent['agent']
            require(isinstance(agent, dict) and agent.get('id') == policy['reviewer_id'] and
                    agent.get('workspace_id') == issue['workspace_id'] and 'archived_at' in agent and
                    agent['archived_at'] is None, 'The specified Multica reviewer is not active in this workspace.')
        row = _update_issue(snapshot, tool, 'assign', command, cwd, issue,
                            {'status': policy['active_status'], 'assignee_id': assignee},
                            ['--assignee-id', assignee, '--status', policy['active_status']],
                            lambda r: r.get('assignee_id') in (None, assignee) and
                            r.get('status') in {*policy['intake_from'], policy['active_status']}, authorize)
        cid = _comment_once(snapshot, tool, 'start-comment', command, cwd, issue,
                            f'Evolis Run: {snapshot["run_id"]}\nDevelopment started.\nRepository: {policy["repository"]}\nBranch: {branch}', authorize)
        return {'ready': True, 'issue_id': issues, 'policy': policy, 'connection': connection, 'branch': branch,
                'assignee_id': assignee, 'status': row['status'], 'comment_id': cid}
    if tool == PREPARE:
        base = gh._remote(cwd, base_ref)
        require(base and _clean(cwd) and gh._remote(cwd, ref) is None,
                'Target missing, worktree dirty, or remote branch already exists.')
        current = _git(cwd, 'rev-parse', 'HEAD')
        local = _local_ref(cwd, ref)
        # Recognize a prior tool-owned local branch creation even if the process died before checkout.
        assert base is not None
        key = 'branch:'+base
        if local is None:
            require(current == snapshot['workspace']['base_sha'], 'Unexpected worktree HEAD before preparation.')
            _git(cwd, 'fetch', '--no-tags', '--no-write-fetch-head', 'origin', base)
            require(gh._remote(cwd, base_ref) == base, 'Target moved during fetch.')
            _once(snapshot, tool, key, authorize, lambda: _git(cwd, 'switch', '-c', branch, base))
        else:
            require(_journal(snapshot, tool, key) and local == current == base and
                    _git(cwd, 'symbolic-ref', 'HEAD') == ref,
                    'Existing local branch is not this Run’s prepared branch.')
        require(_git(cwd, 'symbolic-ref', 'HEAD') == ref and _git(cwd, 'rev-parse', 'HEAD') == base,
                'Prepared branch was not verified.')
        return {'ready': True, 'branch': branch, 'base_sha': base, 'worktree': str(cwd)}
    prepared = gh._receipt(snapshot, PREPARE, accepted=True)
    require(prepared['branch'] == branch, 'Prepared branch identity changed.')
    if tool == gh.CANDIDATE:
        head = args['head_sha']
        require(gh._remote(cwd, base_ref) == prepared['base_sha'],
                'Target drifted; do not publish the initial candidate.')
        _candidate(cwd, head, branch, prepared['base_sha'])
        return {'ready': True, 'head_sha': head}
    if tool == PUBLISH:
        head = gh._receipt(snapshot, gh.CANDIDATE, accepted=True)['head_sha']
        base = prepared['base_sha']
        require(gh._remote(cwd, base_ref) == base, 'Target drifted before push.')
        _candidate(cwd, head, branch, base)
        remote = gh._remote(cwd, ref)
        key = 'initial-push:'+head
        require(remote is None or (remote == head and _journal(snapshot, tool, key)),
                'Remote working branch belongs to another write.')
        if remote is None:
            _once(snapshot, tool, key, authorize,
                  lambda: _git(cwd, 'push', '--no-follow-tags', '--recurse-submodules=no',
                               '--force-with-lease='+ref+':', 'origin', head+':'+ref))
        require(gh._remote(cwd, ref) == head, 'Pushed branch did not read back.')
        return _pr_info(cwd, policy, snapshot, issue, prepared, head, authorize)
    if tool in (gh.REQUEST, gh.REVIEW):
        return _review_round(root, snapshot, cwd, tool, authorize, facts, prepared)
    if tool == UPDATE:
        last = _published(snapshot)
        feedback = gh._receipt(snapshot, gh.REVIEW, allow_pending=True)
        head, old = args['head_sha'], last['head_sha']
        require(feedback.get('state') in ('changes_requested', 'base_changed')
                and feedback['head_sha'] == old and head != old,
                'The current review must request changes or confirm a moved base before the same PR can be updated.')
        base = gh._remote(cwd, base_ref)
        require(base, 'GitHub base is missing.')
        _git(cwd, 'fetch', '--no-tags', '--no-write-fetch-head', 'origin', base)
        _candidate(cwd, head, branch, base)
        _git(cwd, 'merge-base', '--is-ancestor', old, head)
        report = root / 'evolis' / 'evidence' / snapshot['run_id'] / ('review-'+head+'.json')
        try:
            require(report.resolve(strict=True) == report and report.stat().st_size <= 65536, 'Invalid review evidence path.')
            result = json.loads(report.read_bytes())
        except (OSError, ValueError) as exc:
            raise WorkspaceError('Write real review-fix test evidence for the exact new head.') from exc
        require(isinstance(result, dict) and result.get('head_sha') == head and type(result.get('exit_code')) is int and
                result['exit_code'] == 0 and isinstance(result.get('command'), str) and result['command'].strip(),
                'Review fix lacks successful head-bound test evidence.')
        key = 'update:'+old+':'+head
        existing = gh._remote(cwd, ref)
        pr_path = f'repos/{policy["repository"]}/pulls/{last["pr_number"]}'
        pr = gh._gh(cwd, pr_path)
        require(existing == old or (existing == head and _journal(snapshot, tool, key)),
                'Remote branch drifted during revision.')
        require(gh._pr(pr, policy, branch, existing) == last['pr_number'] and pr.get('state') == 'open' and
                pr.get('draft') is False and gh._remote(cwd, base_ref) == base, 'Original open PR or its base drifted.')
        if existing == old:
            _once(snapshot, tool, key, authorize,
                  lambda: _git(cwd, 'push', '--no-follow-tags', '--recurse-submodules=no',
                               'origin', head+':'+ref))
        require(gh._remote(cwd, ref) == head
                and gh._pr(gh._gh(cwd, pr_path), policy, branch, head) == last['pr_number'],
                'The revised head has not read back on the original PR.')
        return {**last, 'head_sha': head, 'base_sha': base}
    merged = gh._receipt(snapshot, gh.REVIEW, accepted=True)
    published = _published(snapshot)
    landed = gh._landing(cwd, policy, branch, published, {'base_sha': published['base_sha']}, url)
    require(landed.get('ready') and landed['merge_sha'] == merged['merge_sha'],
            'No exact verified merge. No cleanup or closure.')
    if tool == CLEANUP:
        worktree = Path(snapshot['workspace']['worktree'])
        repo = Path(snapshot['workspace']['repo_dir'])
        container = Path(snapshot['workspace']['run_container'])
        require(_local_ref(repo, ref) in (None, merged['head_sha']), 'Local branch has other changes.')
        require(container == worktree.parent and container.name == snapshot['run_id'] and not container.is_symlink() and
                (not container.exists() or set(container.iterdir()).issubset({worktree})),
                'Run directory contains other data.')
        if cwd == worktree:
            require(_clean(cwd, ignored=True) and _git(cwd, 'rev-parse', 'HEAD') == merged['head_sha'] and
                    _git(cwd, 'symbolic-ref', 'HEAD') == ref,
                    'Run worktree has local files or an unexpected branch; preserved.')
        remote = gh._remote(cwd, ref)
        require(remote in (None, merged['head_sha']), 'Remote work branch changed. No deletion.')
        if remote is not None:
            _once(snapshot, tool, 'remote-branch', authorize, lambda: _git(cwd, 'push', '--no-follow-tags',
                  '--force-with-lease='+ref+':'+merged['head_sha'], 'origin', ':'+ref))
        require(gh._remote(cwd, ref) is None, 'Remote deletion not verified.')
        if cwd == worktree:
            _once(snapshot, tool, 'worktree', authorize, lambda: _git(repo, 'worktree', 'remove', '--', str(worktree)))
        require(gh.cleanup_recovery_source(snapshot, tool=CLEANUP, removed_now=cwd == worktree) == repo,
                'Local worktree removal not verified.')
        if _local_ref(repo, ref):
            _once(snapshot, tool, 'local-branch', authorize, lambda: _delete_local(repo, ref, merged['head_sha']))
        require(_local_ref(repo, ref) is None, 'Local branch still exists.')
        if container.exists():
            authorize()
            container.rmdir()
        return {'ready': True, 'merge_sha': merged['merge_sha'], 'branch': branch}
    cleaned = gh._receipt(snapshot, CLEANUP, accepted=True)
    require(cleaned['merge_sha'] == merged['merge_sha'] and gh._remote(cwd, ref) is None
            and _local_ref(cwd, ref) is None,
            'Cleanup receipt does not match the merge or a working branch reappeared.')
    summary = (f'Evolis Run: {snapshot["run_id"]}\nDevelopment delivered.\n{landed["pr_url"]}\n'
               f'Merge SHA: {merged["merge_sha"]}\nRun worktree and branches cleaned.')
    owner = _issue_row(command, cwd, issue)
    require(owner.get('assignee_id') == assignee
            and owner.get('status') in (policy['review_status'], policy['done_status']),
            'Original issue owner or status changed after review.')
    cid = _comment_once(snapshot, tool, 'delivery-comment', command, cwd, issue, summary, authorize)
    done = _update_issue(snapshot, tool, 'mark-done', command, cwd, issue,
                         {'status': policy['done_status'], 'assignee_id': assignee},
                         ['--status', policy['done_status']],
                         lambda r: r.get('status') == policy['review_status']
                                   and r.get('assignee_id') == assignee, authorize)
    return {'ready': True, 'issue_id': issues, 'status': done['status'],
            'comment_id': cid, 'merge_sha': merged['merge_sha']}


def _delete_local(repo, ref, expected):
    require(not _git(repo, 'for-each-ref', '--format=%(worktreepath)', ref),
            'Another worktree has checked out this branch.')
    _git(repo, 'update-ref', '-d', ref, expected)


ACCEPTANCE = {f'evolis.development_{node}_receipt': gh.DeliveryVerifier(tool)
              for tool, node in ((ACCEPT, 'intake'), (PREPARE, 'prepare'), (PUBLISH, 'publish'),
                                 (gh.REVIEW, 'review'), (CLEANUP, 'cleanup'), (CLOSE, 'close'))}
