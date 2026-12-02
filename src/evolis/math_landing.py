"""Read-only landing preflight after a completed math-paper PDF Review.

This is not a Task tool, a landing grant, or a proof that GitHub allows a merge.
In particular, nothing here can transition a Draft or request a maintainer.
"""
from . import builtin_math_paper as paper, github_delivery as gh, landing, math_workflow as math
from .math_pdf_candidate import _read_exact_head, require_proof_ancestor
from .multica_intake import _uuid
from .workspace import bound_worktree, github_origin


def _live_refs(cwd, identity):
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
    review = math._accepted(snapshot, 'review', math.REVIEW)
    decision_id = review.get('decision_comment_id')
    gh._require(review.get('ready') is True and review.get('state') == 'approved' and _uuid(decision_id),
                'Expected a committed approval of the reviewed PDF.')
    policy = landing.frozen_policy(snapshot, default_method='merge', required_method='merge')
    if policy is None:
        policy = {'landing_mode': 'manual', 'merge_method': 'merge', 'auto_ready_on_approve': False}
    cwd = bound_worktree(snapshot.get('workspace'), None)
    with gh.project_github_scope(snapshot):
        plan = math._verified_plan(root, snapshot, cwd)
        identity = math._current_pdf(root, snapshot, cwd, plan)
        gh._require(review.get('identity') == identity, 'The current PDF differs from the accepted review.')
        repository, number, head = (identity[k] for k in ('repository', 'pr_number', 'head_sha'))
        url, origin = github_origin(cwd)
        gh._require(origin.casefold() == repository, 'The Git origin does not match the reviewed paper repository.')
        gh._origin(cwd, url)
        source, target, base = _live_refs(cwd, identity)
        compare = gh._gh(cwd, f'repos/{repository}/compare/{base}...{head}')
        merge_base = compare.get('merge_base_commit') if isinstance(compare, dict) else None
        gh._require(isinstance(merge_base, dict) and merge_base.get('sha') == base
                    and compare.get('status') == 'ahead',
                    'The live target must be an ancestor of the reviewed head; integrate and re-review first.')
        lean = math._accepted(snapshot, 'lean', 'evolis_math_lean')['deliverable']['head_sha']
        require_proof_ancestor(cwd, repository, lean, head)
        live_review = paper.read_review(root, snapshot, cwd, identity, reviewer_id=plan['reviewer_id'],
                                        decision_comment_id=decision_id)
        gh._require({**live_review, 'ready': live_review['state'] == 'approved'} == review,
                    'The accepted human PDF decision is no longer current.')
        gh._require(_live_refs(cwd, identity) == (source, target, base),
                    'The paper landing candidate changed during preflight.')
    return {'state': 'separate_landing_authorization_required', 'pr_url': f'https://github.com/{repository}/pull/{number}',
            'identity': identity, 'source_branch': source, 'target_branch': target, 'base_sha': base,
            'lean_head_sha': lean, 'landing_policy': policy}
