"""Controlled Multica handoffs for the bundled development workflows.

The caller verifies the PR or landing, owns the live Task claim and commits
write intents via ``authorize(reserve=True, write_key=...)``. Retain the
intent in the Run even if the provider call fails: only readback may recover
it. These adapters neither publish Git refs nor change Multica issue state.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from hashlib import sha256
import json
import re

from . import builtin_development as dev
from ...connectors.github import github_delivery as gh
from .development_delivery import _issue_row
from ...connectors.multica.multica_delegation import (  # noqa: TID252 - relocatable Hermes payload
    ExecutionObservation, MulticaDelegation,
)
from ...connectors.multica.multica_integration import _load
from ...connectors.multica.multica_intake import _git_scopes, _repo, _settings, _uuid, binding
from ...connectors.multica.trajectory_multica import record_child_span
from ...connectors.git.workspace import WorkspaceError
from ...ports.delegation import MulticaTarget  # noqa: TID252 - relocatable Hermes payload

_RUN_ID = re.compile(r'[0-9a-f]{32}')
_PR = re.compile(r'https://github\.com/([^/]+/[^/]+)/pull/([1-9][0-9]{0,19})')
_VERDICT = re.compile(r'(PASS|CHANGES_REQUESTED|FAIL|BLOCKED) ([0-9a-f]{40})')
_VERDICT_START = re.compile(r'(?:PASS|CHANGES_REQUESTED|FAIL|BLOCKED)\b')
_REVIEW_REPLY_MAX = 24000


def _candidate(snapshot, facts, *, workflows=(dev.GENERIC, dev.EVOLIS)):
    run = snapshot['run_id']
    gh._require(snapshot['definition']['id'] in workflows
                and dev._matches(_RUN_ID, run),
                'Multica collaboration is scoped to bundled development Runs.')
    url, head = facts.get('pr_url'), facts.get('head_sha')
    pr = _PR.fullmatch(url) if isinstance(url, str) else None
    if pr is None or not _repo(pr[1]) or not dev._matches(gh._OID, head):
        raise WorkspaceError('Expected the verified canonical GitHub PR URL and full candidate head.')
    if 'pr_number' in facts:
        gh._require(type(facts['pr_number']) is int and facts['pr_number'] == int(pr[2]),
                    'The verified PR number does not match its URL.')
    return run, url, head, pr[1]


def _context(root, snapshot, cwd, repository, *, issue=None):
    issue = issue if issue is not None else binding(snapshot)
    if (not issue or not _uuid(issue.get('issue_id')) or not _uuid(issue.get('workspace_id'))
            or 'project_id' not in issue or (issue['project_id'] is not None and not _uuid(issue['project_id']))
            or ('repository' in issue and (not _repo(issue['repository'])
                or issue['repository'].casefold() != repository.casefold()))):
        raise WorkspaceError('Expected the verified Run issue binding for this repository.')
    if issue.get('connection') or _load(root) is not None:
        return issue, gh._multica(root, cwd, issue)
    scopes, cli = _settings(root)
    eligible = [s for s in scopes if s['workspace_id'] == issue['workspace_id']
                and s['project_id'] == issue['project_id']
                and s.get('repository', repository).casefold() == repository.casefold()]
    gh._require('--server-url' in cli and eligible and _git_scopes(cwd, eligible),
                'The original Multica issue is outside the current collaboration scope.')
    command = [*cli, '--workspace-id', issue['workspace_id'], 'issue', 'comment']
    return issue, command


def _comment(snapshot, cwd, issue, command, kind, marker, head, body, authorize):
    # Competing calls must reserve the same key even if their payloads differ.
    # Put the connection identity in the exact readback body instead of making
    # it part of the slot and thereby allowing both writes to be reserved.
    key = f'multica-{kind}:{head}'
    scope = sha256(json.dumps([command, issue['issue_id'], issue['project_id']],
                              ensure_ascii=True).encode('ascii')).hexdigest()
    body += f'\n\nEvolis-Scope: {scope}'
    intents = sum(row['kind'] == 'delivery_write_intent' and row.get('write_key') == key
                  for row in snapshot['decisions'])
    gh._require(intents <= 1, 'Ambiguous Multica write reservation; no repeat.')

    gh.remote_read(lambda: _issue_row(command, cwd, issue))
    roots = gh._comments(command, cwd, issue, '--roots-only', '--full')
    found = [r for r in roots if r.get('parent_id') is None and isinstance(r.get('content'), str)
             and marker in r['content'].split('\n', 2)[:2]]
    gh._require(len(found) <= 1, 'Ambiguous Multica comment marker; no repeat.')
    if found:
        gh._require(intents and found[0]['content'] == body,
                    'The matching Multica comment was not reserved with this exact content.')
        comment_id = found[0]['id']
    else:
        if authorize is None or intents:
            raise WorkspaceError('Earlier Multica write is unconfirmed; read back the original comment. No repeat.')
        authorize(reserve=True, write_key=key)
        written = gh._multica_cli(command, [*command, 'add', issue['issue_id'], '--content-stdin', '--output', 'json'],
                                  'Multica comment write', cwd, data=body)
        gh._require(isinstance(written, dict) and _uuid(written.get('id')), 'Multica comment returned no ID.')
        comment_id = written['id']

    thread = gh._comments(command, cwd, issue, '--thread', comment_id, '--full')
    exact = [r for r in thread if r['id'] == comment_id]
    gh._require(len(exact) == 1 and exact[0].get('parent_id') is None and exact[0].get('content') == body,
                'The original Multica comment could not be read back.')
    return comment_id, thread


@dataclass(frozen=True)
class ReviewAttempt:
    backup: bool = False
    primary_failure: dict | None = None


def review(root, snapshot, cwd, facts, authorize, *, promotion_issue=None, reviewer_id=None,
           backup: bool | ReviewAttempt = False):
    """Request or read review of the caller-verified, exact published PR head.

    ``facts`` contains pr_url, pr_number and head_sha. A pending or negative
    result is not Checkout evidence. Only a matching direct PASS with evidence
    from the completed provider Run returns ready=True.
    """
    attempt = backup if isinstance(backup, ReviewAttempt) else ReviewAttempt(backup)
    if attempt.primary_failure is not None:
        read_primary = partial(review, root, snapshot, cwd, facts, None, promotion_issue=promotion_issue)
        current = _reconcile_primary_review(read_primary, attempt.primary_failure)
        if current is not None:
            return {**current, 'backup': False}
    run, url, head, repository = (_candidate(snapshot, facts) if promotion_issue is None else
                                  _candidate(snapshot, facts, workflows=('evolis-release-promote',)))
    gh._require('pr_number' in facts, 'Expected the verified PR number.')
    issue, command = _context(root, snapshot, cwd, repository, issue=promotion_issue)
    reviewer = reviewer_id or dev.resolve_role(root, snapshot, cwd, {'role': 'reviewer'})['agent_id']
    marker = f'Evolis-Review: {run}:{head}' + (':backup' if attempt.backup else '')
    body = (f'[@Reviewer](mention://agent/{reviewer})\n{marker}\nPR: {url}\nHead: {head}\n'
            'Independently review only this exact PR head. Do not modify the PR, repository, or issue. '
            f'Reply directly with `PASS {head}` on the first line and a separate `Evidence: <verification>` line. '
            f'Otherwise reply `CHANGES_REQUESTED {head}`, `FAIL {head}`, or `BLOCKED {head}` on the first line '
            'and explain why on the following lines.')
    kind = 'review-backup' if attempt.backup else 'review'
    operation_id = f'multica-{kind}:{head}'
    target = MulticaTarget('multica:agent', reviewer)

    def resolve(submit):
        return _comment(snapshot, cwd, issue, command, kind, marker, head, body, authorize if submit else None)

    def observe(anchor):
        trigger, _ = anchor
        runs = gh._review_runs(command, cwd, issue, trigger, reviewer)
        state, selected = gh._select_review_run(runs, pinned_id=gh._review_pin(snapshot, trigger, head))
        return ExecutionObservation(selected, pending_reason=state)

    port = MulticaDelegation(operation_id, target, body, resolve=resolve, observe=observe)
    if authorize is not None:
        port.delegate(operation_id, target, body)
    outcome = port.await_operation(operation_id)
    trigger, thread = port.anchor
    result = {'ready': False, 'trigger_comment_id': trigger,
              'workspace_id': issue['workspace_id'], 'issue_id': issue['issue_id'],
              'reviewer_id': reviewer, 'head_sha': head, 'pr_url': url, 'pr_number': facts['pr_number']}
    selected = port.observation.run
    if selected is None:
        return {**result, 'state': outcome.summary}
    record_child_span(root, snapshot, 'review', selected)
    review_id, status = selected['id'], selected['status']
    result['review_run_id'] = review_id
    if status in gh.REVIEW_ACTIVE:
        return {**result, 'state': 'review_in_progress', 'review_status': status}
    if outcome.state == 'failed':
        return {**result, 'state': 'review_run_not_successful', 'review_status': status,
                'failure_reason': outcome.summary, 'recovery': 'human_required'}
    result['review_status'] = status
    return {**result, **_review_verdict(thread, result)}


def _review_verdict(thread, facts):
    replies = [r for r in thread if r.get('parent_id') == facts['trigger_comment_id']
               and r.get('author_type') == 'agent'
               and r.get('author_id') == facts['reviewer_id'] and r.get('source_task_id') == facts['review_run_id']]
    if len(replies) != 1:
        return {'state': 'review_reply_missing_or_ambiguous'}
    result = {'reply_comment_id': replies[0]['id']}
    text = replies[0].get('content')
    lines = text.strip().splitlines() if isinstance(text, str) and len(text) <= _REVIEW_REPLY_MAX else []
    verdict = _VERDICT.fullmatch(lines[0].strip()) if lines else None
    detail = [line.strip() for line in lines[1:] if line.strip()]
    if (not verdict or verdict[2] != facts['head_sha'] or not detail
            or any(_VERDICT_START.match(line) for line in detail)):
        return {**result, 'state': 'unverified_review_verdict'}
    if verdict[1] != 'PASS':
        return {**result, 'state': verdict[1].lower(), 'verdict': verdict[1]}
    if not any(line.startswith('Evidence:') and line[9:].strip() for line in detail):
        return {**result, 'state': 'unverified_review_verdict'}
    return {**result, 'ready': True, 'state': 'approved', 'verdict': 'PASS'}


def _reconcile_primary_review(read_primary, prior):
    """Check the original trigger again before authorizing a promotion backup."""
    if not all(_uuid(prior.get(k)) for k in ('trigger_comment_id', 'review_run_id')):
        raise WorkspaceError('Read back the original promotion review and its execution before retrying.')
    current = read_primary(reviewer_id=prior['reviewer_id'])
    gh._require(current['trigger_comment_id'] == prior['trigger_comment_id'], 'The primary review trigger changed.')
    if current['state'] != 'review_run_not_successful':
        return current
    gh._require(current['review_run_id'] == prior['review_run_id'],
                'Read back the newly observed primary review failure before retrying.')
    return None


def request_maintainer(root, snapshot, cwd, facts, policy, authorize, *, paper_deadline=None):
    """Hand off one exact, already-approved candidate on its bound route.

    The caller must independently read back GitHub before accepting landing;
    a Multica trigger or agent message is not evidence of a merge.
    """
    run, url, head, repository = (_candidate(snapshot, facts) if paper_deadline is None else
                                  _candidate(snapshot, facts, workflows=('math-paper',)))
    pr_policy = facts.get('policy', {})
    base, base_sha = pr_policy.get('base_branch'), facts.get('base_sha')
    method = policy.get('merge_method')
    gh._require('pr_number' in facts and dev._matches(gh._OID, base_sha)
                and isinstance(base, str) and bool(re.fullmatch(r'[A-Za-z0-9._/+\-]{1,255}', base))
                and pr_policy.get('repository', '').casefold() == repository.casefold()
                and method in ('merge', 'squash', 'rebase')
                and policy.get('landing_mode') == 'multica',
                'Maintainer handoff requires the exact approved PR, base, head and method.')
    # Use the existing authenticated issue connection, never a new route
    # supplied by a PR, comment or task invocation.
    workspace = policy.get('multica_workspace_id')
    bound = binding(snapshot) or {}
    gh._require(workspace is None or workspace == bound.get('workspace_id'),
                'The configured maintainer workspace does not match the Run issue binding.')
    agent = policy.get('multica_merge_agent_id')
    if agent is None:
        agent = bound.get('roles', {}).get('maintainer', {}).get('agent_id')
    gh._require(_uuid(agent), 'No maintainer Agent is configured on the approved Multica route.')
    issue, command = _context(root, snapshot, cwd, repository)
    marker = f'Evolis-Maintainer: {run}:{head}'
    transition = ('If the exact PR is still a Draft, mark it Ready and re-read it. '
                  if policy.get('auto_ready_on_approve', True) is True else
                  'Do not change Draft status; if the PR is Draft, stop. ')
    release_checks = ('Verify a fresh successful Release CI after the Ready transition and confirm that the Run '
                      'is attached to this PR, head and base. A non-owner merge also requires an approval '
                      'by a non-author on this exact head. ' if snapshot['definition']['id'] == dev.EVOLIS else '')
    paper_scope = ''
    if paper_deadline is not None:
        from ..math_paper.builtin_math_paper import paper_only

        only_paper = paper_only(snapshot)
        lean = facts.get('lean_head_sha')
        attachment = facts['identity']['attachment_id']
        source = facts['source_branch']
        review = facts.get('review_interaction_id')
        gh._require(method == 'merge' and _uuid(attachment)
                    and isinstance(review, str) and bool(re.fullmatch(r'[0-9a-f]{32}', review))
                    and isinstance(source, str) and bool(re.fullmatch(r'[A-Za-z0-9._/+\-]{1,255}', source))
                    and dev._matches(gh._OID, facts.get('tree_sha'))
                    and (lean is None if only_paper else dev._matches(gh._OID, lean)),
                    'Expected the approved source, PDF, human decision, Lean ancestor and tree.')
        deadline = datetime.fromtimestamp(paper_deadline, timezone.utc).isoformat()
        scope = ('Mode: paper_only (no Lean stage); ' if only_paper else f'Lean ancestor: {lean}; ')
        ancestry = ('the exact target is an ancestor of the head. Preserve the reviewed tree. '
                    if only_paper else 'the exact target and Lean commit are ancestors of the head. '
                    'Preserve the reviewed tree and proof history. ')
        paper_scope = (f'Authorization expires at {deadline}; do not write at or after that time. '
                       f"Source ref: {source}; reviewed tree: {facts['tree_sha']}; "
                       f"{scope}PDF attachment: {attachment}; "
                       f'host-verified native PDF approval: {review} (not a Multica comment). Before writing, verify '
                       f'the attachment is still current and that {ancestry}Do not close the issue. ')
    body = (f'[@Maintainer](mention://agent/{agent})\n{marker}\nPR: {url}\n'
            f'Head: {head}\nBase ref: {base}\nBase SHA: {base_sha}\nMethod: {method}\n\n'
            'This request permits changes only to this exact PR. Verify the repository, PR number, live head '
            'and target ref and SHA before every write. If anything differs, stop. '
            f'{transition}Wait for all required GitHub checks and reviews for the current candidate to pass. '
            f'{release_checks}{paper_scope}'
            'Use the GitHub merge API with the exact head SHA as the compare value and the stated method. '
            'Do not bypass protections, modify branches directly, retry an uncertain write, or publish a release. '
            'Read back the original PR and reply directly with the result and resulting merge SHA, if any.')
    trigger, _ = _comment(snapshot, cwd, issue, command, 'maintainer', marker, head, body, authorize)
    return {**facts, 'ready': False, 'state': 'maintainer_requested', 'maintainer_id': agent,
            'trigger_comment_id': trigger, 'workspace_id': issue['workspace_id'], 'issue_id': issue['issue_id']}


def _report_text(value, *, max_chars=4000):
    gh._require(isinstance(value, str) and 0 < len(value) <= max_chars and value.strip()
                and all(c in '\r\n\t' or c.isprintable() for c in value),
                f'Expected nonempty delivery report text of at most {max_chars} characters per field.')
    # This is an informational comment, not another handoff. Neutralize both
    # simple @mentions and mention URIs, including markup/entity spellings.
    value = value.replace('\r\n', '\n').replace('\r', '\n').strip()
    value = value.replace('&', '&amp;').replace('<', '&lt;').replace('@', '＠')
    return re.sub(r'mention:', 'mention :', value, flags=re.IGNORECASE)


def report(root, snapshot, cwd, facts, authorize):
    """Post or recover one informational report for the verified landing.

    ``facts`` contains pr_url, head_sha, merge_sha, summary and optionally
    test/evidence text. ``ready`` confirms comment readback, not landing itself.
    """
    run, url, head, repository = _candidate(snapshot, facts)
    merge = facts.get('merge_sha')
    gh._require(dev._matches(gh._OID, merge), 'Expected the verified full merge SHA.')
    fields = [('Summary', _report_text(facts.get('summary')))]
    fields += [(name.title(), _report_text(facts[name])) for name in ('test', 'evidence') if name in facts]
    marker = f'Evolis-Report: {run}:{head}'
    body = f'{marker}\nPR: {url}\nHead: {head}\nMerge: {merge}\n\n' + '\n\n'.join(
        f'{label}:\n{text}' for label, text in fields)
    issue, command = _context(root, snapshot, cwd, repository)
    comment_id, _ = _comment(snapshot, cwd, issue, command, 'report', marker, head, body, authorize)
    return {'ready': True, 'report_comment_id': comment_id, 'workspace_id': issue['workspace_id'],
            'issue_id': issue['issue_id'], 'pr_url': url, 'head_sha': head, 'merge_sha': merge}
