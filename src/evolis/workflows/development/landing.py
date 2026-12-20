"""Protected local PR landing, shared by workflows with exact acceptance gates."""
from contextlib import suppress
import json
import re
import time
from tempfile import TemporaryDirectory

from ...connectors.github import github_delivery as gh
from ...connectors.git.workspace import _git


METHODS = ('squash', 'merge', 'rebase')
MODES = ('direct', 'manual', 'multica')
_GITHUB_METHOD_FLAGS = {'merge': 'allow_merge_commit', 'squash': 'allow_squash_merge', 'rebase': 'allow_rebase_merge'}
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


def development_policy(snapshot, *, heat_test):
    return frozen_policy(snapshot, default_method='squash' if heat_test else 'merge',
                         required_method='squash' if heat_test else None)


def verify_prepare_method(cwd, snapshot, repository, *, heat_test):
    """Check repository settings only; branch restrictions and write grants are separate."""
    policy = development_policy(snapshot, heat_test=heat_test)
    method = policy['merge_method'] if policy else 'squash' if heat_test else None
    if method is None:
        return  # Legacy generic Runs never pinned a single merge method.
    settings = gh._gh(cwd, f'repos/{repository}')
    settings = settings if isinstance(settings, dict) else {}
    name = settings.get('full_name')
    gh._require(isinstance(name, str) and name.casefold() == repository.casefold(),
                'Could not verify GitHub repository identity for the merge-method preflight.')
    gh._require(all(type(settings.get(flag)) is bool for flag in _GITHUB_METHOD_FLAGS.values()),
                f'Could not verify allowed merge methods for {repository}; check GitHub access and settings.')
    allowed = [key for key, flag in _GITHUB_METHOD_FLAGS.items() if settings[flag]]
    gh._require(method in allowed,
                f"GitHub does not allow the required merge method '{method}' for {repository} "
                f"(allowed: {', '.join(allowed) or 'none'}). "
                'Enable it on GitHub or start a new Run with a compatible policy.')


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


class ReadyRetryBlocked(gh.ReadyTransitionError):
    """Automatic Ready writes must stop; readback is still allowed."""


def ready_intents(snapshot, tool, key):
    return [row for row in snapshot['decisions'] if row.get('kind') == 'delivery_write_intent'
            and row.get('tool_name') == tool and row.get('write_key') == key]


READY_TOOLS = {'landing': 'evolis_development_confirm_landing', 'land-promote': 'evolis_land_promote'}


def _ready_history(snapshot):
    control = snapshot.get('control') or {}
    binding = (control.get('binding') or {}).get('binding_id')
    if not binding or control.get('execution_allowed') is not True:
        return [], None, None
    rows = snapshot['decisions']
    for task, tool in READY_TOOLS.items():
        claim = (control.get('claims', {}).get(task) or {}).get('claim_id')
        if not claim or snapshot['task_states'].get(task) != 'R':
            continue
        owned = [r for r in rows if (r.get('task_name'), r.get('tool_name'), r.get('binding_id'), r.get('claim_id'),
                                    r.get('stop_revision')) == (task, tool, binding, claim, control.get('stop_revision'))
                 and not (r.get('late_after_stop') or r.get('late_after_takeover'))]
        prior = next((r for r in reversed(owned) if r['kind'] == 'delivery_write_intent'
                      and (r.get('write_key') or '').startswith('ready:')), None)
        if not prior or not prior.get('ready_scope'):
            continue
        candidate = prior['ready_scope']['candidate']
        for row in reversed(owned):
            if row['kind'] != 'task_tool_finished':
                continue
            result = row.get('result') or {}
            if (row.get('status') == 'ok' and (result.get('draft') is False or result.get('ready') is True)
                    and all(result.get(k) == candidate[k] for k in ('pr_number', 'head_sha', 'base_sha'))):
                break
            if row.get('ready_blocker'):
                return owned, row, prior
    return [], None, None


def ready_blocker(snapshot):
    return _ready_history(snapshot)[1]


def ready_wait(snapshot):
    """Resolve a repeatable request without clearing it on a read or transient error."""
    owned, blocker, prior = _ready_history(snapshot)
    if not blocker or any(r.get('ready_operator_request') for r in owned):
        return None, None
    request = next((r for r in reversed(owned) if r['kind'] == 'ready_retry_requested'
                    and r.get('blocked_call_id') == blocker['call_id']
                    and r.get('ready_scope') == prior['ready_scope']), None)
    return (blocker, prior), request


def ready_retry_of(snapshot, tool, key, scope, call):
    intents = ready_intents(snapshot, tool, key)
    if not intents or len(intents) >= gh.READY_ATTEMPTS:
        return None
    prior = intents[-1]
    if (prior.get('ready_operator_request')
            or any(prior.get(k) != call.get(k) for k in ('task_name', 'claim_id', 'binding_id'))
            or prior.get('stop_revision') != snapshot['control'].get('stop_revision')
            or prior.get('ready_scope') != scope):
        return None
    previous = prior['call_id']
    finished = next((row for row in reversed(snapshot['decisions']) if row.get('kind') == 'task_tool_finished'
                     and row.get('call_id') == previous), None)
    if finished is not None:
        if (finished.get('status') != 'error' or finished.get('error_kind') != 'transient_network_error'
                or finished.get('late_after_stop') or finished.get('late_after_takeover')):
            return None
    elif previous != call['call_id'] and not _different_known_turn(prior, call):
        # A different call in the same turn may still be in flight.
        return None
    return previous


def _different_known_turn(prior, call):
    turns = prior.get('turn_id'), call.get('turn_id')
    return all(turn and turn != 'unknown' for turn in turns) and turns[0] != turns[1]


def _ready_state(read_open, node):
    pr = read_open()
    gh._require(pr.get('node_id') == node and type(pr.get('draft')) is bool,
                'PR node or Draft state changed or could not be verified during Ready.')
    return pr['draft'] is False


def _send_ready(cwd, node, read_open):
    """Only an ambiguous mutation, not a failed post-ack read, permits auto-retry."""
    try:
        gh._ready_for_review(cwd, node)
    except gh.TransientNetworkError:
        return False  # Reconcile exact state before another reservation.
    except gh.ReadyTransitionError as exc:
        if _confirmed_ready(read_open, node):
            return True
        raise ReadyRetryBlocked(str(exc)) from None
    if not _confirmed_ready(read_open, node):
        raise ReadyRetryBlocked('GitHub acknowledged Ready but readback disagrees; no automatic replay.')
    return True


def _confirmed_ready(read_open, node):
    try:
        return _ready_state(read_open, node)
    except gh.WorkspaceError:
        raise ReadyRetryBlocked('Could not verify the exact Ready PR; inspect GitHub before retrying.') from None


def _ready_once(cwd, node, read_open):
    try:
        gh._ready_for_review(cwd, node)
    except gh.WorkspaceError:
        if not _ready_state(read_open, node):
            raise
    else:
        gh._require(_ready_state(read_open, node), 'Ready transition not verified; read back the same PR.')


def retry_ready(cwd, current, *, facts, read_open, authorize, allowed, checkpoint, prior, operator=None):
    """Re-read the pinned open PR before every mutation, never retry a merge."""
    node = current.get('node_id')
    gh._require(isinstance(node, str) and _NODE.fullmatch(node), 'GitHub did not identify the exact Draft PR node.')
    key = 'ready:' + facts['head_sha']
    attempts = len(prior)
    scope = {'candidate': facts, 'node': node}
    gh._require(not prior or prior[-1].get('ready_scope') == scope,
                'Earlier Ready write did not pin this exact candidate and PR node; no repeat.')
    latest_checkpoint = prior[-1].get('ready_after', 0) if prior else 0
    limit = attempts + 1 if operator else gh.READY_ATTEMPTS
    while True:
        if attempts:
            time.sleep(gh._BACKOFF[min(attempts - 1, len(gh._BACKOFF) - 1)])
            if _ready_state(read_open, node):
                return
        if attempts >= limit:
            raise ReadyRetryBlocked('Automatic Ready retries exhausted; inspect GitHub before taking action.')
        if checkpoint is not None:
            latest_checkpoint = max(latest_checkpoint, checkpoint())
        if _ready_state(read_open, node):
            gh._require(attempts > 0, 'Draft changed before Ready; no write.')
            return
        gh._require(allowed(), 'Draft or authorization changed before Ready; no write.')
        opts: dict = {'ready_scope': scope, 'ready_attempt': attempts + 1, 'ready_retry': bool(attempts)}
        if checkpoint is not None:
            opts['ready_after'] = latest_checkpoint
        if operator:
            opts['ready_operator_request'] = operator['request_id']
        authorize(reserve=True, write_key=key, **opts)
        attempts += 1
        if _send_ready(cwd, node, read_open):
            return


def execute_local(cwd, path, facts, policy, *, snapshot, tool, read_open, authorize,
                  merge_allowed, release_checkpoint=None, release_checks=None, retry_transition=False,
                  ready_only=False):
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
    scope = {'candidate': facts, 'node': current.get('node_id')}
    gh._require(not marker or marker.get('ready_scope', scope) == scope,
                'Earlier Ready write is for a different candidate or PR node; no further write.')
    checkpoint = marker.get('ready_after', 0) if marker else 0
    operator = ready_wait(snapshot)[1] if ready_only else None
    gh._require(not ready_only or operator, 'No current operator request to retry Ready.')
    if ready_only and current.get('draft') is False:
        return {**facts, 'ready': False, 'state': ('manual_landing_required' if mode == 'manual'
                                                  else 'github_checks_pending_or_blocked'), 'draft': False}
    if current.get('draft') is True and policy['auto_ready_on_approve']:
        if retry_transition:
            retry_ready(cwd, current, facts=facts, read_open=read_open, authorize=authorize,
                        allowed=lambda: mode != 'direct' or merge_allowed(), checkpoint=release_checkpoint,
                        prior=ready_intents(snapshot, tool, ready_key), operator=operator)
            return {**facts, 'ready': False, 'state': ('github_checks_pending_or_blocked' if mode == 'direct'
                                                      else 'manual_landing_required'), 'draft': False}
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
        _ready_once(cwd, node, read_open)
        current = {**current, 'draft': False}
        if mode == 'direct':
            # Never reuse pre-transition checks from the same tool call.
            return {**facts, 'ready': False, 'state': 'github_checks_pending_or_blocked'}
    if mode == 'manual' or ready_only:
        return {**facts, 'ready': False, 'state': 'manual_landing_required', 'draft': current.get('draft')}

    def mergeable(pr):
        return (pr.get('node_id') == current.get('node_id') and pr.get('draft') is False
                and pr.get('mergeable') is True and pr.get('mergeable_state') == 'clean')

    if not mergeable(current) or release_checks is not None and not release_checks(checkpoint):
        return {**facts, 'ready': False, 'state': 'github_checks_pending_or_blocked'}
    gh._require(mergeable(read_open()) and merge_allowed(), 'PR or merge authorization changed; no merge requested.')
    authorize(reserve=True, write_key=merge_key)
    # GitHub compares the head, not the approved base. Neither a failed reply
    # nor a still-open PR proves that another PUT is safe. Always use the
    # caller's exact-PR/target/tree readback, even if the response is lost.
    with suppress(gh.TransientNetworkError):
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
        git(tmp, 'fetch', '--no-tags', '--filter=blob:none', 'origin', gh._ref(tmp, facts['policy']['base_branch']))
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
