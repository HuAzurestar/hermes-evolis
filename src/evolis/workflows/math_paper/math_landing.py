"""Separate, exact-candidate landing after a completed math-paper PDF Review."""
from datetime import datetime, timezone
import time

from . import builtin_math_paper as paper
from ...connectors.github import github_delivery as gh
from ..development import landing
from . import math_workflow as math
from .math_pdf_candidate import _pr_side, _read_exact_head, require_proof_ancestor
from ...core.config.workflow_config import PAPER_LANDING, frozen
from ...connectors.git.workspace import bound_worktree, github_origin

TASK = 'paper-landing'
LAND = 'evolis_math_paper_land'
ACTION = 'paper_landing'
OFFER_TTL = 24 * 3600
GRANT_TTL = 30 * 60
_TERMINAL_KEYS = ('merge:', 'multica-maintainer:')


def _live_refs(cwd, identity, *, pr=None):
    if pr is None:
        pr = _read_exact_head(cwd, identity)
    source, target, base = pr['head'].get('ref'), pr['base'].get('ref'), pr['base'].get('sha')
    gh._require(all(isinstance(ref, str) and ref for ref in (source, target)) and source != target
                and isinstance(base, str) and gh._OID.fullmatch(base)
                and base != identity['head_sha'], 'Expected distinct source and target at exact commits.')
    gh._require(gh._remote(cwd, gh._ref(cwd, source)) == identity['head_sha']
                and gh._remote(cwd, gh._ref(cwd, target)) == base,
                'The paper PR refs do not match the live head and target.')
    return source, target, base


def preflight(root, snapshot):
    """Pin a landing candidate, without accepting or performing any write.

    The PDF decision covers the PR head and attachment, not the target. Pin a
    live target for a future, separate approval. Requiring the target to be in
    the reviewed head's history guarantees a merge commit would retain the
    reviewed tree. Do not silently switch to squash/rebase: that can discard
    the accepted Lean commit's ancestry.
    """
    gh._require(snapshot.get('definition', {}).get('id') == paper.WORKFLOW
                and snapshot.get('task_states', {}).get('review') == 'S',
                'Complete the math-paper human PDF Review first.')

    policy = landing_policy(snapshot)
    cwd = bound_worktree(snapshot.get('workspace'), None)
    with gh.project_github_scope(snapshot):
        plan = math._verified_plan(root, snapshot, cwd)
        paper.require_native_reviewer(root, plan['reviewer_id'])
        review = math.accepted_native_review(snapshot, plan['reviewer_id'])
        candidate = math._current_pdf(root, snapshot, cwd, plan)
        identity = paper.review_identity(candidate)
        gh._require(review.get('identity') == identity, 'The current PDF differs from the accepted review.')
        repository, number, head = (identity[k] for k in ('repository', 'pr_number', 'head_sha'))
        url, origin = github_origin(cwd)
        gh._require(origin.casefold() == repository, 'The Git origin does not match the reviewed paper repository.')
        gh._origin(cwd, url)
        source, target, base = _live_refs(cwd, identity)
        gh._require(identity.get('base_sha', base) == base,
                    'The live target differs from the reviewed comparison base; rebuild and re-review first.')
        compare = gh._gh(cwd, f'repos/{repository}/compare/{base}...{head}')
        merge_base = compare.get('merge_base_commit') if isinstance(compare, dict) else None
        gh._require(isinstance(merge_base, dict) and merge_base.get('sha') == base
                    and compare.get('status') == 'ahead',
                    'The live target must be an ancestor of the reviewed head; integrate and re-review first.')
        lean = None
        if not paper.paper_only(snapshot):
            lean = math._accepted(snapshot, 'lean', 'evolis_math_lean')['deliverable']['head_sha']
            require_proof_ancestor(cwd, repository, lean, head)

        gh._require(_live_refs(cwd, identity) == (source, target, base),
                    'The paper landing candidate changed during preflight.')
    return {'state': 'separate_landing_authorization_required', 'pr_url': f'https://github.com/{repository}/pull/{number}',
            **{key: candidate[key] for key in paper.REVIEW_LINKS if key in candidate},
            'identity': identity, 'source_branch': source, 'target_branch': target, 'base_sha': base,
            'lean_head_sha': lean, 'landing_policy': policy, 'review_interaction_id': review['interaction_id']}


def landing_policy(snapshot):
    return landing.frozen_policy(snapshot, default_method='merge', required_method='merge') or {
        'landing_mode': 'manual', 'merge_method': 'merge', 'auto_ready_on_approve': False}


def review_landing_mode(snapshot):
    return landing_policy(snapshot)['landing_mode'] if _enabled(snapshot) else 'review_only'


def _enabled(snapshot):
    return (snapshot['definition']['id'] == paper.WORKFLOW and frozen(snapshot).get(PAPER_LANDING) is not False
            and any(node['id'] == TASK and node.get('rely') == ['review'] and LAND in node['task']['tools']
                    for node in snapshot['definition'].get('tasks', ())))


def _offer(snapshot, claim):
    from ..release_promote.release_promotion import offer_retired

    bid = snapshot['control']['binding']['binding_id']
    for index in reversed(range(len(snapshot['decisions']))):
        row = snapshot['decisions'][index]
        if (row.get('kind') == 'task_tool_finished' and row.get('status') == 'ok'
                and row.get('tool_name') == LAND and row.get('task_name') == TASK and row.get('claim_id') == claim
                and row.get('binding_id') == bid and row.get('stop_revision') == snapshot['control'].get('stop_revision')
                and not (row.get('late_after_stop') or row.get('late_after_takeover'))
                and row['result'].get('authorization', {}).get('action') == ACTION):
            if not offer_retired(snapshot, TASK, claim, bid, row['call_id']):
                return index, row
            break
    return None


def _decision(snapshot, index, offer, *, stop_revision):
    bid, claim, call_id = offer['binding_id'], offer['claim_id'], offer['call_id']
    return next((row for row in reversed(snapshot['decisions'][index + 1:])
                 if row.get('kind') in ('clarify_result', 'interaction_result') and row.get('task_name') == TASK
                 and (row.get('claim_id'), row.get('binding_id')) == (claim, bid)
                 and row.get('stop_revision') == stop_revision
                 and call_id in (row.get('development_approval'), row.get('development_declined'))), {})


def pending_approval(snapshot, task, claim):
    if task == TASK and _enabled(snapshot) and (found := _offer(snapshot, claim)):
        index, row = found
        if not _decision(snapshot, index, row, stop_revision=snapshot['control'].get('stop_revision')):
            return row['call_id'], row['result']['clarify']['questions'][0]
    return None


def approval_context(snapshot, task, claim, questions):
    current = pending_approval(snapshot, task, claim)
    return current[0] if current and questions == [current[1]] else None


def _granted(snapshot, found, *, stop_revision):
    if found:
        index, offer = found
        grant = offer['result']['authorization']
        decision = _decision(snapshot, index, offer, stop_revision=stop_revision)
        approved = decision.get('approved_at')
        if (decision.get('development_approval') == offer['call_id']
                and isinstance(approved, (int, float)) and not isinstance(approved, bool)
                and grant['expires'] - OFFER_TTL <= approved < grant['expires']):
            return offer['call_id'], approved, approved + GRANT_TTL
    return None


def require_live_grant(snapshot, grant):
    """Check again inside the host's live claim/write reservation CAS."""
    claim = snapshot['control']['claims'][TASK]['claim_id']
    current = _granted(snapshot, _offer(snapshot, claim), stop_revision=snapshot['control'].get('stop_revision'))
    gh._require(current == grant and grant is not None
                and grant[1] <= time.time() < grant[2],
                'The exact paper landing approval is no longer active; no write sent.')
    return current[0] if current else None


def terminal_intent(snapshot):
    """A potentially terminal delivery reservation can only be reconciled."""
    return next((row for row in reversed(snapshot['decisions']) if row.get('kind') == 'delivery_write_intent'
                 and row.get('tool_name') == LAND and (row.get('write_key') or '').startswith(_TERMINAL_KEYS)), None)


def _reserved_offer(snapshot, intent):
    """Allow readback of a reserved write after takeover, not reuse of its grant."""
    return next(((i, row) for i, row in enumerate(snapshot['decisions'])
                 if row.get('kind') == 'task_tool_finished' and row.get('status') == 'ok'
                 and row.get('tool_name') == LAND and row.get('task_name') == TASK
                 and not (row.get('late_after_stop') or row.get('late_after_takeover'))
                 and row['result'].get('authorization', {}).get('action') == ACTION
                 and row['call_id'] == intent.get('approval_call_id')
                 and (row.get('claim_id'), row.get('binding_id')) == (intent['claim_id'], intent['binding_id'])), None)


def _candidate(root, snapshot, cwd):
    verified = preflight(root, snapshot)
    identity = verified['identity']
    repository, number, head = (identity[k] for k in ('repository', 'pr_number', 'head_sha'))
    commit = gh._gh(cwd, f'repos/{repository}/git/commits/{head}')
    tree = (commit.get('tree') or {}).get('sha') if isinstance(commit, dict) and commit.get('sha') == head else None
    gh._require(isinstance(tree, str) and gh._OID.fullmatch(tree), 'Could not verify the reviewed commit tree.')
    url, _ = github_origin(cwd)
    return {k: v for k, v in verified.items() if k != 'state'} | {
        'head_sha': head, 'pr_number': number, 'tree_sha': tree,
        'policy': {'repository': repository, 'url': url, 'base_branch': verified['target_branch']}}


def _new_offer(facts):
    from ..development.builtin_pipeline import APPROVE, DECLINE

    expires = time.time() + OFFER_TTL
    identity = facts['identity']
    lean = f"Lean {facts['lean_head_sha']}" if facts['lean_head_sha'] is not None else 'Mode: paper_only (no Lean stage)'
    text = (f"Authorize paper landing for {facts['pr_url']}? {landing.approval_summary(facts['landing_policy'])} "
            f"Source {facts['source_branch']} at {facts['head_sha']}; target {facts['target_branch']} at "
            f"{facts['base_sha']}; tree {facts['tree_sha']}; {lean}; PDF "
            f"{identity['attachment_id']} (comment {identity['comment_id']}); native review "
            f"{facts['review_interaction_id']}. "
            f"Answer by {datetime.fromtimestamp(expires, timezone.utc).isoformat()}; permission lasts 30 minutes "
            'after approval. No tag, release, or issue status changes.')
    return {**facts, 'ready': False, 'state': 'paper_landing_approval_required',
            'authorization': {'action': ACTION, 'scope': facts, 'expires': expires},
            'clarify': {'questions': [{'question': text, 'choices': [DECLINE, APPROVE]}]}}


def _verify_merge(cwd, pr, facts, grant):
    repo = facts['policy']['repository']
    gh._require(type(pr.get('number')) is int and pr['number'] == facts['pr_number']
                and _pr_side(pr, 'head', repo).get('ref') == facts['source_branch']
                and _pr_side(pr, 'head', repo).get('sha') == facts['head_sha']
                and _pr_side(pr, 'base', repo).get('ref') == facts['target_branch'],
                'The merged PR identity differs from the approved paper candidate.')
    try:
        merged_at = datetime.strptime(pr.get('merged_at', ''), '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc).timestamp()
    except (ValueError, TypeError):
        merged_at = 0
    gh._require(grant is not None and int(grant[1]) <= merged_at < grant[2],
                'No matching paper landing approval covered the merge time.')
    gh._origin(cwd, facts['policy']['url'])
    verified = landing.read_landing(cwd, pr, facts, methods=('merge',), expected_tree=facts['tree_sha'])
    return {**verified, 'state': 'paper_landing_verified', 'approval_call_id': grant[0] if grant else None}


def execute(root, snapshot, cwd, tool, args, authorize):
    """Offer explicitly, write only on explicit land=true + a native grant, otherwise read."""
    from ..development.builtin_collaboration import request_maintainer
    from ..development.builtin_pipeline import _merge_permission

    gh._require(tool == LAND and _enabled(snapshot) and snapshot['task_states'].get('review') == 'S',
                'Protected paper landing requires the opted-in Task and completed PDF Review.')
    gh._require(not args or len(args) == 1 and next(iter(args)) in ('request_approval', 'land')
                and next(iter(args.values())) is True, 'Use empty args, request_approval=true, or land=true.')
    claim = snapshot['control']['claims'][TASK]['claim_id']
    intent = terminal_intent(snapshot)
    found = _reserved_offer(snapshot, intent) if intent else _offer(snapshot, claim)
    stop_revision = (intent if intent else snapshot['control']).get('stop_revision')
    grant = _granted(snapshot, found, stop_revision=stop_revision)
    prior = found[1]['result']['authorization']['scope'] if found else None

    def path(facts):
        return f"repos/{facts['policy']['repository']}/pulls/{facts['pr_number']}"

    if prior:
        pr = gh._gh(cwd, path(prior))
        if isinstance(pr, dict) and pr.get('merged') is True:
            return _verify_merge(cwd, pr, prior, grant)

    # Once a potentially terminal write is reserved, only readback can settle it.
    if intent:
        gh._require(prior is not None, 'Expected the approval for the reserved paper landing.')
        return {**(prior or {}), 'ready': False, 'state': 'paper_landing_unconfirmed'}
    facts = _candidate(root, snapshot, cwd)
    policy = facts['landing_policy']
    if args.get('request_approval'):
        if prior == facts and found:
            offer = found[1]['result']
            if grant and grant[1] <= time.time() < grant[2]:
                return {**facts, 'ready': False, 'state': 'paper_landing_approved'}
            if time.time() < offer['authorization']['expires']:
                decision = _decision(snapshot, *found, stop_revision=stop_revision)
                gh._require('development_declined' not in decision, 'Paper landing was declined for this candidate.')
                if not decision:
                    # Persisted offer identity must remain the original call_id.
                    return {**facts, 'ready': False, 'state': 'paper_landing_offer_pending', 'clarify': offer['clarify']}
        return _new_offer(facts)
    if not args:
        return {**facts, 'ready': False, 'state': 'paper_landing_preflight'}
    gh._require(facts == prior, 'No exact landing approval for the current paper candidate.')
    require_live_grant(snapshot, grant)

    def guarded(**kwargs):
        require_live_grant(snapshot, grant)
        authorize(**kwargs, paper_grant=grant)

    def read_open():
        gh._require(_candidate(root, snapshot, cwd) == facts,
                    'The approved paper candidate changed; no further write.')
        pr = _read_exact_head(cwd, facts['identity'])
        gh._require(_live_refs(cwd, facts['identity'], pr=pr) ==
                    (facts['source_branch'], facts['target_branch'], facts['base_sha']),
                    'The approved paper refs changed; no further write.')
        return pr

    if policy['landing_mode'] == 'multica':
        def dispatch_guard(**kwargs):
            read_open()  # The adapter makes additional provider reads before reserving the comment.
            guarded(**kwargs)
        return request_maintainer(root, snapshot, cwd, facts, policy, dispatch_guard,
                                  paper_deadline=grant[2] if grant else None)

    pending = landing.execute_local(cwd, path(facts), facts, policy, snapshot=snapshot, tool=LAND,
                                    read_open=read_open, authorize=guarded,
                                    merge_allowed=lambda: _merge_permission(root, paper.WORKFLOW,
                                                                              facts['policy']['repository']))
    return pending if pending is not None else _verify_merge(cwd, gh._gh(cwd, path(facts)), facts, grant)
