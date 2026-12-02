"""Protected local PR landing, shared by workflows with exact acceptance gates."""
import json
import re
from tempfile import TemporaryDirectory

from . import github_delivery as gh
from .workspace import _git


METHODS = ('squash', 'merge', 'rebase')
MODES = ('direct', 'manual', 'multica')
_NODE = re.compile(r'[A-Za-z0-9_+/=-]{1,255}')


def frozen_policy(snapshot, *, default_method, required_method=None):
    """Return only landing inputs from the immutable resolved workflow config.

    None means the Run predates the resolved config (legacy caller rules apply).
    Do not read profile files here: a setting change must not retarget approval.
    """
    scope = snapshot.get('execution_scope') or {}
    if 'workflow_config' not in scope and 'workflow_config' not in snapshot:
        return None
    config = scope.get('workflow_config', snapshot.get('workflow_config'))
    gh._require(isinstance(config, dict), 'Invalid frozen workflow config.')
    raw = config.get('landing')
    gh._require(isinstance(raw, dict), 'Invalid frozen landing policy.')
    mode = raw.get('landing_mode', 'manual')
    method = raw.get('merge_method', default_method)
    auto_ready = raw.get('auto_ready_on_approve', True)
    gh._require(mode in MODES and method in METHODS and type(auto_ready) is bool,
                'Invalid frozen landing mode, merge method, or Ready setting.')
    gh._require(required_method is None or method == required_method,
                f'This target requires the {required_method} merge method.')
    policy = {'landing_mode': mode, 'merge_method': method, 'auto_ready_on_approve': auto_ready}
    if mode == 'multica':
        roles = config.get('roles', {})
        role = roles.get('maintainer', {}) if isinstance(roles, dict) else {}
        gh._require(isinstance(role, dict), 'Invalid frozen maintainer role.')
        for key in ('multica_merge_agent_id', 'multica_workspace_id'):
            value = raw.get(key, config.get(key))
            if key == 'multica_merge_agent_id' and value is None:
                value = role.get('agent_id')
            if value is not None:
                gh._require(isinstance(value, str) and value, 'Invalid frozen maintainer routing.')
                policy[key] = value
    return policy


def approval_summary(policy):
    ready = 'automatic Ready allowed' if policy['auto_ready_on_approve'] else 'no automatic Ready'
    return f"Landing: {policy['landing_mode']}; method: {policy['merge_method']}; {ready}."


def _linear_trees(cwd, base, tip, *, git=_git):
    """Trees of a nonempty, linear series rooted at the exact approved base."""
    rows = git(cwd, 'log', '--reverse', '--format=%H %P %T', f'{base}..{tip}').splitlines()
    parent, trees = base, []
    for row in rows:
        fields = row.split()
        if len(fields) != 3 or fields[1] != parent:
            return []
        parent, _, tree = fields
        trees.append(tree)
    return trees if parent == tip else []


def validate_candidate(cwd, facts, method):
    head, base = facts.get('head_sha'), facts.get('base_sha')
    gh._require(all(isinstance(oid, str) and gh._OID.fullmatch(oid) for oid in (head, base)) and head != base,
                'Landing requires distinct full candidate head and base SHAs.')
    if method == 'rebase':
        gh._require(_linear_trees(cwd, base, head), 'Rebase landing requires a linear candidate rooted at the approved base.')


def execute_local(cwd, path, facts, policy, *, snapshot, tool, read_open, authorize,
                  merge_allowed, release_checkpoint=None, release_checks=None):
    """Attempt an accepted local action. None means a merge was sent; read it back.

    read_open must revalidate head, base, repository, source and target refs.
    authorize must atomically reserve the write key under the live task claim.
    A repository permission grant is required for direct merge, never for Ready-only manual mode.
    """
    mode, method = policy['landing_mode'], policy['merge_method']
    gh._require(mode in ('direct', 'manual') and method in METHODS, 'Not an authorized local landing policy.')
    validate_candidate(cwd, facts, method)
    if mode == 'direct':
        gh._require(merge_allowed(), 'This Profile is not permitted to merge this repository. Ask the authorized operator.')
    current = read_open()
    head = facts['head_sha']
    ready_key, merge_key = 'ready:' + head, 'merge:' + head
    intents = {row.get('write_key'): row for row in snapshot['decisions']
               if row.get('kind') == 'delivery_write_intent' and row.get('tool_name') == tool}
    gh._require(merge_key not in intents, 'Earlier merge write unconfirmed; read back the same PR. No repeat.')
    marker = intents.get(ready_key)
    checkpoint = marker.get('ready_after', 0) if marker else 0
    if current.get('draft') is True and policy['auto_ready_on_approve']:
        gh._require(marker is None, 'Earlier Ready write unconfirmed; read back the same PR. No repeat.')
        node = current.get('node_id')
        gh._require(isinstance(node, str) and _NODE.fullmatch(node), 'GitHub did not identify the exact Draft PR node.')
        checkpoint = release_checkpoint() if release_checkpoint is not None else 0
        current = read_open()
        gh._require(current.get('draft') is True and current.get('node_id') == node
                    and (mode != 'direct' or merge_allowed()), 'Draft or authorization changed before Ready; no write.')
        # Ready is scoped separately from merge and never grants merge permission.
        if release_checkpoint is None:
            authorize(reserve=True, write_key=ready_key)
        else:
            authorize(reserve=True, write_key=ready_key, ready_after=checkpoint)
        gh._ready_for_review(cwd, node)
        current = read_open()
        gh._require(current.get('draft') is False, 'Ready transition not verified; read back the same PR.')
        if mode == 'direct':
            # Never reuse pre-transition checks from the same tool call.
            return {**facts, 'ready': False, 'state': 'github_checks_pending_or_blocked'}
    if mode == 'manual':
        return {**facts, 'ready': False, 'state': 'manual_landing_required', 'draft': current.get('draft')}

    def mergeable(pr):
        return pr.get('draft') is False and pr.get('mergeable') is True and pr.get('mergeable_state') == 'clean'

    if not mergeable(current) or release_checks is not None and not release_checks(checkpoint):
        return {**facts, 'ready': False, 'state': 'github_checks_pending_or_blocked'}
    gh._require(mergeable(read_open()) and merge_allowed(), 'PR or merge authorization changed; no merge requested.')
    authorize(reserve=True, write_key=merge_key)
    result = gh._cli(['gh', 'api', '--hostname', 'github.com', '--method', 'PUT', path + '/merge', '--input', '-'],
                     'Exact-head merge', cwd, data=json.dumps({'sha': head, 'merge_method': method}))
    gh._require(isinstance(result, dict) and result.get('merged') is True,
                'Merge unconfirmed. Read back the original PR; do not repeat the write.')
    return None


def read_landing(cwd, pr, facts, *, methods, expected_tree=None, git=_git):
    """Verify the landed commit against the live target, tree and allowed topology.

    An exact one-commit rebase can be indistinguishable from a squash in Git;
    multicommit rebase needs the entire ordered series of candidate trees.
    """
    merged, base, head = pr.get('merge_commit_sha'), facts['base_sha'], facts['head_sha']
    gh._require(pr.get('state') == 'closed' and pr.get('merged') is True
                and isinstance(merged, str) and gh._OID.fullmatch(merged),
                'Waiting for the authorized operator to merge the approved PR (not closed without merge).')
    validate_candidate(cwd, facts, 'rebase' if methods == ('rebase',) else None)
    with TemporaryDirectory(prefix='evolis-pipeline-landing-') as tmp:
        git(tmp, 'init', '--quiet', '--bare', '--object-format=sha1')
        url = facts['policy']['url']
        git(tmp, 'remote', 'add', 'origin', url)
        gh._origin(tmp, url)
        git(tmp, 'fetch', '--no-tags', 'origin', gh._ref(tmp, facts['policy']['base_branch']))
        tip = git(tmp, 'rev-parse', 'FETCH_HEAD^{commit}')
        git(tmp, 'merge-base', '--is-ancestor', merged, tip)
        parents = git(tmp, 'rev-list', '--parents', '-1', merged).split()
        allowed = (('merge' in methods and parents == [merged, base, head])
                   or ('squash' in methods and parents == [merged, base])
                   or ('rebase' in methods and bool(trees := _linear_trees(cwd, base, head, git=git))
                       and _linear_trees(tmp, base, merged, git=git) == trees))
        tree = expected_tree or git(cwd, 'rev-parse', head + '^{tree}')
        gh._require(allowed and git(tmp, 'rev-parse', merged + '^{tree}') == tree,
                    'Landed tree or parents do not match the approved candidate and merge method.')
    return {**facts, 'ready': True, 'merge_sha': merged, 'target_sha': tip}
