"""Native independent review of an exact release-promotion candidate."""
from ..development import builtin_collaboration as collaboration
from ...connectors.github import github_delivery as gh
from . import release_promotion as promotion
from ...connectors.multica.multica_intake import _uuid


IDENTITY = ('pr_number', 'pr_url', 'head_sha', 'base_sha', 'tree_sha')
_RESTART = ('This Run has a frozen scope. Do not retry. Ask the operator to Cancel it and start '
            'evolis-release-promote with the confirmed source issue_url.')


def issue_for(snapshot):
    scope = snapshot.get('execution_scope') or {}
    issue = scope.get('issue')
    gh._require(scope.get('tracker') == 'multica' and isinstance(issue, dict)
                and all(_uuid(issue.get(k)) for k in ('issue_id', 'workspace_id')),
                'Native promotion review requires a verified Multica source issue. ' + _RESTART)
    return issue


def pinned_source(snapshot):
    if 'review' in snapshot['task_states']:
        reviewer_for(issue_for(snapshot))
    return (snapshot.get('execution_scope') or {}).get('promotion_source_run')


def _agent_id(issue, name):
    roles = issue.get('roles')
    role = roles.get(name) if isinstance(roles, dict) else None
    return role.get('agent_id') if isinstance(role, dict) else None


def reviewer_for(issue, backup=False):
    primary = _agent_id(issue, 'reviewer')
    if not backup:
        gh._require(_uuid(primary), 'Configure a Multica reviewer before restarting. ' + _RESTART)
        return primary
    reviewer = _agent_id(issue, 'maintainer')
    gh._require(_uuid(reviewer) and reviewer != primary,
                'No distinct reviewer is configured for this promotion review attempt.')
    return reviewer


def review(root, snapshot, cwd, facts, args, authorize):
    retry = args == {'retry': True} and args.get('retry') is True
    gh._require(not args or retry, 'Use empty arguments for review or retry=true after provider failure.')
    pr = promotion.pr_facts(cwd, facts, facts['head_sha'], facts['pr_number'])
    gh._require(pr.get('state') == 'open' and pr.get('merged') is False,
                'Only the exact open promotion PR may be reviewed.')
    issue = issue_for(snapshot)
    backup_key = 'multica-review-backup:' + facts['head_sha']
    backup = any(row.get('kind') == 'delivery_write_intent' and row.get('tool_name') == promotion.REVIEW
                 and row.get('write_key') == backup_key for row in snapshot['decisions'])
    primary_failure = None
    if retry:
        gh._require(not backup, 'The backup attempt is already reserved; read it back without retry.')
        control = snapshot['control']
        claim = control['claims']['review']['claim_id']
        owner = control['binding']['binding_id']
        latest = next((row['result'] for row in reversed(snapshot['decisions'])
                       if row.get('kind') == 'task_tool_finished' and row.get('tool_name') == promotion.REVIEW
                       and row.get('task_name') == 'review' and row.get('claim_id') == claim
                       and row.get('binding_id') == owner and row.get('status') == 'ok'
                       and not (row.get('late_after_stop') or row.get('late_after_takeover'))), {})
        gh._require(latest.get('state') == 'review_run_not_successful'
                    and latest.get('review_status') in gh.REVIEW_TERMINAL - {'completed'}
                    and latest.get('reviewer_id') == reviewer_for(issue)
                    and all(latest.get(k) == facts[k] for k in IDENTITY),
                    'Read back an attributable failure of the primary review before retrying.')
        backup = True
        primary_failure = latest
    result = collaboration.review(root, snapshot, cwd, facts, authorize, promotion_issue=issue,
                                  reviewer_id=reviewer_for(issue, backup),
                                  backup=collaboration.ReviewAttempt(backup, primary_failure))
    alternate = _agent_id(issue, 'maintainer')
    if (result.get('recovery') == 'human_required' and not backup and _uuid(alternate)
            and alternate != result.get('reviewer_id')):
        result = {**result, 'recovery': 'backup_available'}
    return {**result, **{k: facts[k] for k in IDENTITY}, 'backup': result.get('backup', backup)}
