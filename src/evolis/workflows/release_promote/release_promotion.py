"""Pinned Git inputs and version selection for an already published heat test."""
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import time
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from typing import Any

from ...connectors.github import github_delivery as gh
from ...core.config.environment import generic_child_env
from ...train import assembly  # noqa: TID252 - relocatable Hermes payload
from .release_policy import PolicyError, release_plan
from . import landing_gate, promotion_review, train_binding, train_rollback
from ...connectors.git.workspace import EVOLIS_REPO, GitCommandFailure, WorkspaceError, _git, github_origin
from .merge_recovery import merge_time, merge_with_readback

PACK = assembly
WORKFLOW = 'evolis-release-promote'
PREPARE, VERIFY = 'evolis_prepare_promote', 'evolis_verify_promote'
REVIEW = 'evolis_review_promote'
LAND = 'evolis_land_promote'
STAGES = {PREPARE: 'prepare-promote', VERIFY: 'verify-promote', REVIEW: 'review', LAND: 'land-promote'}
TARGETS = {'develop': 'preview', 'main': 'latest'}
APPROVE_PUBLISH = 'Approve publishing this exact Draft'
DECLINE_PUBLISH = 'Do not publish'
HEAT = re.compile(r'release-([0-9]{14})-([a-f0-9]{3})')
VERSION = re.compile(r'(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:\.(0|[1-9][0-9]*))?')

def select_version(base, target, tags):
    """Select a legal successor without skipping a develop batch on a stale ref."""
    match = VERSION.fullmatch(base)
    if not match or target not in TARGETS:
        raise WorkspaceError('Invalid promotion target or base version.')
    major, minor, batch = (int(part or 0) for part in match.groups())
    if target == 'develop':
        version = f'{major}.{minor}.{batch + 1}'
        if version in tags:
            raise WorkspaceError('Next preview tag is already occupied; refresh the target, do not skip its batch.')
        return version
    series = [(major, minor)]
    for tag in tags:
        candidate = VERSION.fullmatch(tag)
        if candidate and candidate[3] is None:
            series.append((int(candidate[1]), int(candidate[2])))
    major, minor = max(series)
    return f'{major}.{minor + 1}'

def pin_heat(cwd, source):
    match = HEAT.fullmatch(source) if isinstance(source, str) else None
    if not match:
        raise WorkspaceError('Source must be an exact release-YYYYMMDDhhmmss-sha3 branch in this repository.')
    try:
        datetime.strptime(match[1], '%Y%m%d%H%M%S')
    except ValueError as exc:
        raise WorkspaceError('Invalid heat release timestamp.') from exc
    head = gh._remote(cwd, f'refs/heads/{source}')
    if not head:
        raise WorkspaceError('Heat branch is not present on the bound origin.')
    _git(cwd, 'fetch', '--no-tags', 'origin', f'refs/heads/{source}')
    gh._require(_git(cwd, 'rev-parse', 'FETCH_HEAD^{commit}') == head, 'Heat branch changed during fetch.')
    from ..development.builtin_pipeline import _version
    package = _version(cwd, head)
    match_version = re.fullmatch(r'([0-9]+\.[0-9]+\.[0-9]+)\.post([0-9]{14})\+g([a-f0-9]{3})', package)
    if not match_version or match_version.groups()[1:] != match.groups():
        raise WorkspaceError('Remote heat branch does not contain its expected released package.')
    tag = '.'.join(match_version.groups())
    gh._require(tag_commit(cwd, tag) == head, 'The fixed heat tag does not resolve to the source commit.')
    return head, tag

def tag_commit(cwd, tag):
    ref = f'refs/tags/{tag}'
    rows = _git(cwd, 'ls-remote', 'origin', ref, ref + '^{}').splitlines()
    refs = {}
    for row in rows:
        oid, sep, name = row.partition('\t')
        gh._require(sep and name in (ref, ref + '^{}') and gh._OID.fullmatch(oid) and name not in refs,
                    'Remote returned an invalid tag identity.')
        refs[name] = oid
    return refs.get(ref + '^{}') or refs.get(ref)

def pin_preview(cwd, source):
    from ..development.builtin_pipeline import _version
    gh._require(source == 'develop', 'Stable promotion must start on the published develop line, not a heat branch.')
    ref = 'refs/heads/develop'
    sha = gh._remote(cwd, ref)
    gh._require(sha, 'No remote develop ref.')
    _git(cwd, 'fetch', '--no-tags', 'origin', ref)
    gh._require(_git(cwd, 'rev-parse', 'FETCH_HEAD^{commit}') == sha, 'Develop changed during fetch.')
    tag = _version(cwd, sha)
    from .release_policy import PREVIEW
    gh._require(re.fullmatch(PREVIEW, tag) and tag_commit(cwd, tag) == sha,
                'Develop tip must have its reviewed fixed preview tag before stable promotion.')
    return sha, tag

def check_source(cwd, plan):
    train_binding.check_sources(cwd, plan, gh._remote, tag_commit)

def prepare(cwd, repository, source, target, *, source_commit=None):
    gh._require(target in TARGETS, 'Promotion target must be develop or main.')
    gh._require(not _git(cwd, 'status', '--porcelain'), 'Prepare requires a clean isolated worktree.')
    if target == 'main':
        if source_commit is not None:
            # Re-check the original published heat identity, then require its
            # presence in the reviewed preview; never branch from it for main.
            heat, _ = pin_heat(cwd, source)
            gh._require(heat == source_commit, 'Heat ref does not match the original Run landing.')
            source = 'develop'
        source_sha, source_tag = pin_preview(cwd, source)
        gh._require(source_commit is None or ancestor(cwd, source_commit, source_sha),
                    'The original heat-test landing must already be integrated into published develop.')
    else:
        source_sha, source_tag = pin_heat(cwd, source)
        gh._require(source_commit is None or source_commit == source_sha, 'Heat ref does not match the original Run landing.')
    target_ref = f'refs/heads/{target}'
    base = gh._remote(cwd, target_ref)
    if base is None:
        raise WorkspaceError('Promotion target does not exist on origin.')
    _git(cwd, 'fetch', '--no-tags', 'origin', target_ref)
    gh._require(_git(cwd, 'rev-parse', 'FETCH_HEAD^{commit}') == base, 'Target changed during fetch.')
    gh._require(not ancestor(cwd, source_sha, base), 'Source is already integrated into the target.')
    from ..development.builtin_pipeline import _version
    tags = [line.split('\t', 1)[1].removeprefix('refs/tags/') for line in
            _git(cwd, 'ls-remote', '--tags', '--refs', 'origin').splitlines()]
    version = select_version(_version(cwd, base), target, tags)
    branch = f'release-promote-{target}-{datetime.now(timezone.utc):%Y%m%d%H%M%S}-{source_sha[:3]}'
    gh._require(not gh._remote(cwd, f'refs/heads/{branch}'), 'Promotion branch already exists on origin.')
    _git(cwd, 'switch', '-c', branch, source_sha)
    try:
        _git(cwd, '-c', 'user.name=Evolis', '-c', 'user.email=promotion@users.noreply.github.com',
             'merge', '--no-commit', '--no-ff', base)
    except GitCommandFailure:
        if not _git(cwd, 'diff', '--name-only', '--diff-filter=U'):
            raise
    conflicts = _git(cwd, 'diff', '--name-only', '--diff-filter=U', '-z').split('\0')[:-1]
    return {'ready': True, 'repository': repository, 'branch': branch, 'source_branch': source,
            'source_sha': source_sha, 'source_tag': source_tag, 'base_branch': target, 'base_sha': base,
            'version': version, 'alias': TARGETS[target], 'conflicts': conflicts}

def ancestor(cwd, a, b):
    try:
        _git(cwd, 'merge-base', '--is-ancestor', a, b)
        return True
    except GitCommandFailure as exc:
        if exc.facts.get('exit_code') == 1:
            return False
        raise

def validate_head(cwd, plan):
    from ..development.builtin_pipeline import _version
    gh._require(_git(cwd, 'symbolic-ref', '--short', 'HEAD') == plan['branch']
                and not _git(cwd, 'status', '--porcelain'), 'Commit the conflict resolution on the clean promotion branch.')
    head = _git(cwd, 'rev-parse', 'HEAD^{commit}')
    train_binding.validate_train_head(cwd, plan, head)
    gh._require(head != plan['source_sha'] and head != plan['base_sha']
                and all(ancestor(cwd, plan[key], head) for key in ('source_sha', 'base_sha')),
                'Candidate must contain both the pinned heat and target commits.')
    gh._require(_version(cwd, head) == plan['version'], 'Candidate has the wrong planned release version.')
    repo = {'full_name': plan['repository']}
    refs = {'base': {'ref': plan['base_branch'], 'repo': repo},
            'head': {'ref': plan['branch'], 'repo': repo}}
    try:
        fixed, channel, method = release_plan(refs, _version(cwd, plan['base_sha']), plan['version'])
    except PolicyError as exc:
        raise WorkspaceError(str(exc)) from exc
    gh._require((fixed, channel, method) == (plan['version'], plan['alias'], 'merge'),
                'Release gate did not authorize this version and merge method.')
    gh._require(gh._remote(cwd, f"refs/heads/{plan['base_branch']}") == plan['base_sha'],
                'Target advanced; prepare and test a fresh candidate.')
    check_source(cwd, plan)
    gh._require(not tag_commit(cwd, plan['version']), 'Candidate fixed tag is already occupied.')
    return head, _git(cwd, 'rev-parse', head + '^{tree}')

TEST_COMMAND = ('uv', 'run', '--no-project', '--with', '.', 'python', '-m', 'unittest', 'discover', '-s', 'tests')
DEBUG_TEST_COMMAND = (*TEST_COMMAND, '-v')
_LOG = logging.getLogger(__name__)
_TEST_LINE = r'(test_[A-Za-z0-9_]{1,80}) \((test_[A-Za-z0-9_]{1,80}\.[A-Za-z0-9_.]{1,120})\)'

def _test_failure_summary(exc):
    summary = f'Full promotion test suite failed (exit {exc.returncode}).'
    failures = []
    last = None
    for line in (exc.stderr or b'')[-65536:].decode(errors='replace').splitlines():
        failure = re.fullmatch(r'(?:FAIL|ERROR): ' + _TEST_LINE, line)
        progress = re.match(_TEST_LINE + r' \.\.\.(?: |$)', line)
        match = failure or progress
        if match is None:
            loader = re.fullmatch(r'ERROR: (test_[A-Za-z0-9_]{1,80}) \(unittest\.loader\._FailedTest\)', line)
            hook = re.fullmatch(r'ERROR: ((?:setUp|tearDown)(?:Class|Module)) \((test_[A-Za-z0-9_.]{1,120})\)', line)
            label = ('import ' + loader[1] if loader else
                     f'{hook[1]} {hook[2]}' if hook else None)
            if label and len(failures) < 5 and label not in failures:
                failures.append(label)
            continue
        method, test_id = match.groups()
        if not test_id.endswith('.' + method):
            test_id += '.' + method
        if progress:
            last = test_id
        elif len(failures) < 5 and test_id not in failures:
            failures.append(test_id)
    if failures:
        summary += ' Failing tests: ' + ', '.join(failures) + '.'
    if last:
        summary += ' Last test reported: ' + last + '.'
    if not failures and not last:
        stderr = (exc.stderr or b'')[-65536:].lower()
        if b'tls handshake' in stderr:
            summary += ' Diagnostic category: TLS handshake.'
        elif any(marker in stderr for marker in
                 (b'failed to build', b'no solution found', b'failed to download', b'failed to fetch')):
            summary += ' Diagnostic category: dependency preparation.'
    return summary

def test_candidate(cwd, head, *, debug=False):
    """Test committed content in an isolated directory, not ignored local files."""
    with TemporaryDirectory(prefix='evolis-promote-test-') as directory:
        if debug:
            _LOG.info('promotion.verify stage=checkout')
        _git(directory, 'init', '--quiet')
        _git(directory, 'fetch', '--quiet', '--no-tags', str(Path(cwd).resolve()), head)
        _git(directory, 'checkout', '--quiet', '--detach', head)
        started = time.monotonic()
        if debug:
            _LOG.info('promotion.verify stage=run_unittest')
        env = {key: value for key, value in generic_child_env().items() if key.upper() != 'PYTHONPATH'}
        try:
            subprocess.run(DEBUG_TEST_COMMAND if debug else TEST_COMMAND,
                           cwd=directory, check=True, capture_output=True, timeout=600, env=env)
        except subprocess.CalledProcessError as exc:
            summary = _test_failure_summary(exc)
            _LOG.warning('promotion.verify stage=unittest_finished elapsed=%.2fs %s',
                         time.monotonic() - started, summary)
            raise WorkspaceError(summary) from exc
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise WorkspaceError('Could not complete the full promotion test suite.') from exc
        if debug:
            _LOG.info('promotion.verify stage=unittest_finished exit=0 elapsed=%.2fs', time.monotonic() - started)

def prior(snapshot: dict[str, Any], tool: str) -> dict[str, Any]:
    task = STAGES[tool]
    gh._require(snapshot['task_states'].get(task) == 'S', f'Checkout must first complete {task}.')
    rows = snapshot['decisions']
    revisions = _revisions(snapshot) if tool in (VERIFY, REVIEW) else []
    if revisions:
        rows = rows[revisions[-1][0] + 1:]
    checked_out = next((row for row in reversed(rows) if row.get('kind') == 'checkout'
                        and row.get('task_name') == task and row.get('action') == 'success'
                        and row.get('to') == 'S'), {})
    call = checked_out.get('metadata', {}).get('call_id')
    if call:
        scope = (task, checked_out.get('claim_id'), checked_out.get('binding_id'))
        for row in reversed(rows):
            if (row.get('kind') == 'task_tool_finished' and row.get('tool_name') == tool
                    and row.get('call_id') == call and row.get('status') == 'ok'
                    and (row.get('task_name'), row.get('claim_id'), row.get('binding_id')) == scope
                    and row.get('result', {}).get('ready') is True
                    and not (row.get('late_after_stop') or row.get('late_after_takeover'))):
                return row['result']
    raise WorkspaceError('Missing the committed ready receipt from the preceding promotion stage.')

def pr_facts(cwd, plan, head, number, *, allow_base_drift=False):
    repo = plan['repository']
    path = f'repos/{repo}/pulls/{number}'
    pr = gh._gh(cwd, path)
    gh._require(isinstance(pr, dict) and pr.get('number') == number, 'GitHub did not return the requested PR.')
    for field, branch, commit in (('head', plan['branch'], head), ('base', plan['base_branch'], plan['base_sha'])):
        data = pr.get(field) or {}
        # GitHub advances the base record on merged PRs. The landed parents
        # independently recover and prove the exact historical base below.
        gh._require(data.get('ref') == branch and (data.get('repo') or {}).get('full_name') == repo
                    and (field == 'base' and (allow_base_drift or pr.get('merged') is True)
                         or data.get('sha') == commit),
                    'PR does not match the pinned repository, branches and commits.')
    return pr

def _assert_unmerged(pr):
    gh._require(pr.get('merged') is False and pr.get('state') in ('open', 'closed'),
                'The previous PR is merged or its merge status is unconfirmed; read back the landing.')

def _require_unmerged(cwd, facts):
    _assert_unmerged(pr_facts(cwd, facts, facts['head_sha'], facts['pr_number'], allow_base_drift=True))

def _close_superseded(snapshot, cwd, facts, authorize, action):
    from ..development.builtin_pipeline import _patch_pr
    for _, previous in _revisions(snapshot):
        number, head = previous['pr_number'], previous['head_sha']
        pr = pr_facts(cwd, previous, head, number, allow_base_drift=True)
        _assert_unmerged(pr)
        if pr['state'] == 'closed':
            continue
        gh._require(pr.get('draft') is True and approval(snapshot, action, facts) is None,
                    'Only an unmerged Draft may be retired under current authorization.')
        authorize(reserve=True, write_key=f'supersede:{number}:{head}')
        _patch_pr(cwd, f"repos/{previous['repository']}/pulls/{number}", state='closed')
        closed = pr_facts(cwd, previous, head, number, allow_base_drift=True)
        gh._require(closed.get('state') == 'closed' and closed.get('merged') is False,
                    'Superseded Draft closure unconfirmed.')

def _check_superseded_landing(cwd, revisions, facts, pr, merged):
    """Allow GitHub's inherited merge marker only after proving the new merge."""
    for _, previous in revisions:
        old_head = previous['head_sha']
        old = pr_facts(cwd, previous, old_head, previous['pr_number'], allow_base_drift=True)
        if old.get('merged') is not True:
            _assert_unmerged(old)
            continue
        old_time, landed_time = merge_time(old), merge_time(pr)
        # GitHub can report the inherited head itself as merge_commit_sha.
        # The ordered first parent must not already contain that head.
        gh._require(old.get('state') == 'closed'
                    and previous['repository'] == facts['repository']
                    and previous['base_branch'] == facts['base_branch']
                    and old_head != facts['head_sha'] and ancestor(cwd, old_head, facts['head_sha'])
                    and not ancestor(cwd, old_head, facts['base_sha'])
                    and old.get('merge_commit_sha') in (old_head, merged)
                    and old_time is not None and landed_time is not None and old_time >= landed_time,
                    'The previous PR was independently merged or its inherited merge cannot be verified.')

def revision_candidate(snapshot: dict[str, Any], cwd: Path) -> dict[str, Any]:
    """Read the checked-out candidate before atomically superseding it."""
    from ..development.builtin_pipeline import _reserved
    facts = prior(snapshot, VERIFY)
    gh._require(not _reserved(snapshot, LAND, 'merge:' + facts['head_sha']),
                'Read back the outstanding merge before revising this promotion.')
    _origin(snapshot, cwd)
    _require_unmerged(cwd, facts)
    return facts

def _revisions(snapshot):
    return [(index, row['promotion_revision']) for index, row in enumerate(snapshot['decisions'])
            if row.get('kind') == 'checkout' and row.get('task_name') in (STAGES[REVIEW], STAGES[LAND])
            and row.get('action') == 'revise' and row.get('promotion_revision')]

def _revision_plan(snapshot, cwd, original, revisions, *, create):
    """Describe a new local branch; never switch or write a remote ref here."""
    from ..development.builtin_pipeline import _version
    index, previous = revisions[-1]
    for row in snapshot['decisions'][index + 1:]:
        if (row.get('kind') == 'task_tool_finished' and row.get('tool_name') == VERIFY
                and row.get('status') == 'ok' and row.get('result', {}).get('state') == 'revision_prepared'
                and row['result'].get('revision_generation') == index + 1
                and not (row.get('late_after_stop') or row.get('late_after_takeover'))):
            return row['result']
    gh._require(create, 'First call verify-promote with revise=true to pin the new branch plan.')
    check_source(cwd, original)
    target = original['base_branch']
    ref = f'refs/heads/{target}'
    base = gh._remote(cwd, ref)
    gh._require(base, 'Promotion target does not exist on origin.')
    _git(cwd, 'fetch', '--no-tags', 'origin', ref)
    gh._require(_git(cwd, 'rev-parse', 'FETCH_HEAD^{commit}') == base, 'Target changed during fetch.')
    gh._require(not ancestor(cwd, original['source_sha'], base), 'Source is already integrated into the target.')
    gh._require(ancestor(cwd, previous['base_sha'], base), 'Target history was rewritten; cannot safely revise.')
    tags = [line.split('\t', 1)[1].removeprefix('refs/tags/') for line in
            _git(cwd, 'ls-remote', '--tags', '--refs', 'origin').splitlines()]
    version = select_version(_version(cwd, base), target, tags)
    used = {f['branch'] for _, f in revisions}
    now = datetime.now(timezone.utc)
    for offset in range(60):
        stamp = now + timedelta(seconds=offset)
        branch = f'release-promote-{target}-{stamp:%Y%m%d%H%M%S}-{original["source_sha"][:3]}'
        ref = f'refs/heads/{branch}'
        if branch not in used and not _git(cwd, 'branch', '--list', branch) and not gh._remote(cwd, ref):
            return {**original, 'ready': False, 'state': 'revision_prepared', 'branch': branch,
                    'revision_generation': index + 1,
                    'base_sha': base, 'version': version, 'conflicts': [], 'start_sha': previous['head_sha']}
    raise WorkspaceError('Could not allocate a fresh promotion branch.')

def from_run(store, repository, run_id):
    from ..development.builtin_pipeline import EVOLIS, LAND as HEAT_LAND, _ready
    if store is None or not isinstance(run_id, str) or not re.fullmatch(r'[a-f0-9]{32}', run_id):
        raise WorkspaceError('Expected a completed Evolis development Run ID.')
    source = store.read(run_id)
    gh._require(source['definition']['id'] == EVOLIS and all(state == 'S' for state in source['task_states'].values()),
                'Source Run must be a completed Evolis heat-test Run.')
    landed = _ready(source, HEAT_LAND)
    policy = landed['policy']
    gh._require(policy['repository'] == repository, 'Source Run is from another repository.')
    return policy['base_branch'], landed['merge_sha']

def source_run_for_issue(store: Any, issue: dict[str, Any], source_run_id: str | None = None) -> str:
    from ...connectors.multica.multica_intake import BINDING_IDENTITY, binding
    matches = []
    for row in store.list_runs():
        if ((source_run_id is not None and row['run_id'] != source_run_id)
                or row['definition']['id'] != 'evolis-development' or not row['task_states']
                or any(state != 'S' for state in row['task_states'].values())):
            continue
        bound = binding(row)
        if bound and all(bound.get(key) == issue.get(key) for key in BINDING_IDENTITY):
            matches.append(row['run_id'])
    if len(matches) != 1:
        raise WorkspaceError('No unique completed heat-test Run; supply a matching source_run_id with issue_url.')
    from_run(store, issue['repository'], matches[0])
    return matches[0]

def _retirement_scope(snapshot):
    return [dict(pr_number=old['pr_number'], head_sha=old['head_sha']) for _, old in _revisions(snapshot)]

def approval_context(snapshot, task, claim, presentation):
    if snapshot['definition']['id'] != WORKFLOW or not presentation:
        return None
    binding = snapshot['control']['binding']['binding_id']
    for row in reversed(snapshot['decisions']):
        result = row.get('result', {})
        form = result.get('clarify', {}).get('questions')
        if (row.get('kind') == 'task_tool_finished' and row.get('status') == 'ok'
                and row.get('tool_name') in (VERIFY, LAND) and row.get('task_name') == task
                and row.get('claim_id') == claim and row.get('binding_id') == binding
                and not (row.get('late_after_stop') or row.get('late_after_takeover'))):
            scope = result.get('authorization', {}).get('scope', {})
            return (row['call_id'] if form == presentation
                    and scope.get('superseded_drafts', []) == _retirement_scope(snapshot) else None)
    return None

def offer_retired(snapshot, task, claim, binding, call_id):
    return any(row.get('kind') == 'interaction_expired_recovered'
               and (row.get('task_name'), row.get('claim_id'), row.get('binding_id'), row.get('expired_offer_call_id'))
               == (task, claim, binding, call_id) for row in snapshot['decisions'])

def approval(snapshot: dict[str, Any], action: str, facts: dict[str, Any]) -> dict[str, Any] | None:
    from ..development.builtin_pipeline import APPROVE, DECLINE
    task = STAGES[VERIFY if action == 'publish' else LAND]
    control = snapshot['control']
    claim = control['claims'][task]['claim_id']
    binding = control['binding']['binding_id']
    scope = train_binding.train_approval_scope(facts, action)
    if action == 'merge':
        scope['pr_number'] = facts['pr_number']
    retired = _retirement_scope(snapshot)
    # An older offer did not authorize any Draft closure, even for the same head.
    if retired:
        scope['superseded_drafts'] = retired
    now = time.time()
    decisions = snapshot['decisions']
    for index in range(len(decisions) - 1, -1, -1):
        row = decisions[index]
        result = row.get('result') or {}
        grant = result.get('authorization') or {}
        if (row.get('kind') != 'task_tool_finished' or row.get('status') != 'ok'
                or row.get('tool_name') != (VERIFY if action == 'publish' else LAND)
                or row.get('task_name') != task or row.get('claim_id') != claim or row.get('binding_id') != binding
                or row.get('late_after_stop') or row.get('late_after_takeover') or grant.get('action') != action):
            continue
        # Never revive an older offer after a replacement candidate or deadline.
        expires = grant.get('expires')
        if (grant.get('scope') != scope or not isinstance(expires, (float, int)) or isinstance(expires, bool)
                or offer_retired(snapshot, task, claim, binding, row['call_id'])):
            break
        for record in reversed(decisions[index + 1:]):
            if (record.get('kind') in ('interaction_result', 'clarify_result') and record.get('task_name') == task
                    and record.get('claim_id') == claim and record.get('binding_id') == binding
                    and record.get('stop_revision') == control.get('stop_revision')):
                if record.get('development_approval') == row['call_id']:
                    approved = record.get('approved_at')
                    if (isinstance(approved, (float, int)) and not isinstance(approved, bool)
                            and expires - 24 * 3600 <= approved < expires
                            and approved <= now < approved + 30 * 60):
                        return None
                    break  # Missing, expired or invalid approval: issue a fresh request.
                if record.get('development_declined') == row['call_id'] and now < expires:
                    raise WorkspaceError('The requested action was declined for this candidate.')
        else:
            if now < expires:
                return result
        break
    expires = now + 24 * 3600
    deadline = datetime.fromtimestamp(expires, timezone.utc).isoformat()
    label = 'push a new candidate ref and open a Draft Merge PR' if action == 'publish' else (
        f'mark PR #{facts["pr_number"]} Ready and merge it by Merge commit after checks')
    superseded = ', '.join(f"#{old['pr_number']} at {old['head_sha']}" for old in retired)
    retirement = f' This also closes any still-open superseded Drafts: {superseded}.' if superseded else ''
    text = (f'Authorize Evolis to {label} in {scope["repository"]} by {deadline}? '
            f'Source {scope["branch"]} at {scope["head_sha"]}, target {scope["base_branch"]} '
            f'at {scope["base_sha"]}, tested tree {scope["tree_sha"]}.{retirement} No tag or channel changes.'
            + train_binding.train_approval_details(facts, action))
    choices = [APPROVE_PUBLISH, DECLINE_PUBLISH] if action == 'publish' else [APPROVE, DECLINE]
    return {**facts, 'ready': False, 'state': f'{action}_approval_required',
            'authorization': {'action': action, 'scope': scope, 'expires': expires},
            'clarify': {'questions': [{'question': text, 'choices': choices}]}}

def publish_draft(snapshot, cwd, facts, authorize, *, revised=False):
    from ..development.builtin_pipeline import _reserved
    repository, branch, head, base = (facts[k] for k in ('repository', 'branch', 'head_sha', 'base_branch'))
    path = f'repos/{repository}/pulls'
    # Read back a previous write even when its reply was lost. Never create a second PR.
    from urllib.parse import urlencode
    query = urlencode({'state': 'all', 'head': repository.split('/')[0] + ':' + branch, 'per_page': 100})
    found = gh._gh(cwd, f'{path}?{query}')
    gh._require(isinstance(found, list) and len(found) <= 1, 'Promotion source has ambiguous PR history.')
    if found:
        train_binding.reconcile_publish(snapshot, facts, draft=True)
        gh._require(not revised or _reserved(snapshot, VERIFY, 'draft:' + head),
                    'The revised Draft was not created by this Run’s publishing route.')
        number = found[0].get('number')
        gh._require(type(number) is int and number > 0, 'Promotion Draft has no verified PR number.')
        return number
    if pending := approval(snapshot, 'publish', facts):
        return pending
    remote = gh._remote(cwd, ref := f'refs/heads/{branch}')
    train_binding.reconcile_publish(snapshot, facts, remote=remote)
    gh._require(not revised or remote is None or _reserved(snapshot, VERIFY, 'push:' + head),
                'The revised source ref already exists outside this Run’s publishing route.')
    if revised:
        gh._require(remote in (None, head) and validate_head(cwd, facts) == (head, facts['tree_sha']),
                    'Promotion refs no longer match the authorized candidate.')
        _close_superseded(snapshot, cwd, facts, authorize, 'publish')
    if remote is None:
        gh._require(approval(snapshot, 'publish', facts) is None, 'Draft authorization expired before pushing.')
        authorize(reserve=True, write_key='push:' + head)
        _git(cwd, 'push', f'--force-with-lease={ref}:', 'origin', f'{head}:{ref}')
    gh._require(gh._remote(cwd, ref) == head and validate_head(cwd, facts) == (head, facts['tree_sha']),
                'Promotion refs no longer match the authorized candidate.')
    gh._require(approval(snapshot, 'publish', facts) is None, 'Draft authorization expired before creation.')
    authorize(reserve=True, write_key='draft:' + head)
    created = gh._gh(cwd, path, body={'title': f'Promote Evolis {facts["version"]} to {base}', 'head': branch,
                                     'base': base, 'draft': True, 'maintainer_can_modify': False,
                                     'body': train_binding.train_changelog(facts)})
    number = created.get('number') if isinstance(created, dict) else None
    gh._require(type(number) is int and number > 0, 'Draft creation unconfirmed; read back the same source.')
    return number

@dataclass(frozen=True)
class _DirectLanding:
    release_ci: dict

class CIIntegrationMismatch(WorkspaceError):
    pass

def _input_job(cwd, facts, run):
    rid, attempt = run['id'], run['run_attempt']
    if not all(type(n) is int and n > 0 for n in (rid, attempt)):
        raise ValueError
    data = gh._gh(cwd, f"repos/{facts['repository']}/actions/runs/{rid}/attempts/{attempt}/jobs")
    job, = data['jobs']
    steps = job['steps']
    step, = (s for s in steps if s['name'] == 'Record integration input')
    numbers = [s['number'] for s in steps]
    ids = (data['total_count'], job['id'], job['run_id'], job['run_attempt'], *numbers)
    if not (isinstance(data['jobs'], list) and isinstance(steps, list)
            and all(type(n) is int and n > 0 for n in ids) and data['total_count'] == 1
            and job['run_id'] == rid and job['run_attempt'] == attempt and job['head_sha'] == facts['head_sha']
            and job['name'] == 'release-integration' and numbers == sorted(set(numbers))
            and all(s['status'] == 'completed' and s['conclusion'] == 'success' for s in (job, step))):
        raise ValueError
    return job['id'], step

def _input_block(rows, step, pattern):
    command = "git show -s --format='commit=%H tree=%T parents=%P' HEAD"
    start, = (i for i, row in enumerate(rows) if row.endswith(' ##[group]Run ' + command))
    end, = (i for i, row in enumerate(rows) if re.search(r'\bcommit=[0-9a-f]{40} ', row))
    stamps, body = zip(*(r.split(' ', 1) for r in rows[start:end+2]), strict=True)
    lower, upper = (datetime.strptime(step[k], '%Y-%m-%dT%H:%M:%SZ') for k in ('started_at', 'completed_at'))
    times = [datetime.strptime(t[:19], '%Y-%m-%dT%H:%M:%S') for t in stamps]
    return (all(re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{7}Z', t) for t in stamps)
            and list(stamps) == sorted(stamps)
            and lower <= times[0] <= times[-2] <= upper and body[0] == '##[group]Run ' + command
            and body[1] in (command, '^[[36;1m' + command + '^[[0m')
            and all(s.startswith(('shell: ', 'env:', '  ')) and '##[' not in s for s in body[2:-3])
            and body[-3] == '##[endgroup]' and pattern.fullmatch(body[-2])
            and body[-1] == "##[group]Run python -m pip install 'tomli>=2,<3'")

def check_ci_tree(cwd, facts, run):
    args = ['gh', 'run', 'view', str(run['id']), '--repo', facts['repository'], '--log']
    if type(run.get('run_attempt')) is int:
        args.extend(('--attempt', str(run['run_attempt'])))
    env = gh.cli_environment('gh')
    def read_log():
        try:
            return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True, timeout=45, env=env)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            error = (gh.TransientNetworkError('Release CI log: transient network or service failure.')
                     if gh.transient_remote(exc) else WorkspaceError('Could not verify Release CI integration log.'))
        raise error
    lines = gh.remote_read(read_log).stdout.splitlines()
    identity = f'tree={facts["tree_sha"]} parents={facts["base_sha"]} {facts["head_sha"]}'
    pattern = re.compile(r'\bcommit=[a-f0-9]{40} ' + re.escape(identity) + '$')
    labelled = 'release-integration\tRecord integration input\t'
    records = [line for line in lines if re.search(r'\bcommit=[a-f0-9]{40} ', line)]
    if len(records) == 1 and records[0].startswith(labelled) and pattern.search(records[0]):
        return
    # Missing labels: require a complete, ordered replay of the exact attempt's sole job log.
    prefix = 'release-integration\tUNKNOWN STEP\t'
    if lines and all(line.startswith(prefix) for line in lines):
        try:
            job_id, step = _input_job(cwd, facts, run)
            rows = [line[len(prefix):].replace('\x1b', '^[') for line in lines]
            if _input_block(rows, step, pattern):
                args = ['gh', 'api', '--hostname', 'github.com', '--method', 'GET', '--allow-escape-sequences',
                        f"repos/{facts['repository']}/actions/jobs/{job_id}/logs"]
                if gh.remote_read(read_log).stdout.replace('\x1b', '^[').splitlines() == rows:
                    return
        except WorkspaceError:
            raise
        except (KeyError, ValueError, TypeError, IndexError):
            pass
    raise CIIntegrationMismatch('Release CI did not log the pinned integration tree and parents.')

def _matches_ci_tree(cwd, facts, run):
    # A mismatch can be an older run for the same head and a different base.
    # Transport failures still fail closed rather than looking like a mismatch.
    try:
        check_ci_tree(cwd, facts, run)
    except CIIntegrationMismatch:
        return False
    return True

def land_direct(root, snapshot, cwd, facts, pr, authorize, *, ready_only=False):
    from ..development.builtin_pipeline import _evolis_checks, _merge_permission, _release_ci
    from ..development.landing import ready_intents, ready_wait, retry_ready
    repo, head, number = (facts[k] for k in ('repository', 'head_sha', 'pr_number'))
    gh._require(_merge_permission(root, WORKFLOW, repo), 'Direct merge is not allowed for this Profile; use manual readback.')
    gh._require(pr.get('state') == 'open', 'Only an open PR can be landed.')
    operator = ready_wait(snapshot)[1] if ready_only else None
    gh._require(not ready_only or operator, 'No current operator request to retry Ready.')
    if pending := approval(snapshot, 'merge', facts):
        gh._require(not ready_only, 'Merge authorization expired or changed before Ready; no write.')
        return pending
    ready_key = 'ready:' + head
    prior = ready_intents(snapshot, LAND, ready_key)
    checkpoint = prior[-1].get('ready_after', 0) if prior else 0
    gh._require(validate_head(cwd, facts) == (head, facts['tree_sha']), 'Candidate drifted before landing.')
    def read_pr():
        return pr_facts(cwd, facts, head, number)
    def allowed():
        return (validate_head(cwd, facts) == (head, facts['tree_sha'])
                and _merge_permission(root, WORKFLOW, repo) and approval(snapshot, 'merge', facts) is None)
    if pr.get('draft') is True:
        def read_open():
            current = read_pr()
            gh._require(current.get('state') == 'open' and current.get('merged') is not True,
                        'The exact PR must still be open before Ready.')
            return current
        retry_ready(cwd, pr, facts=facts, read_open=read_open,
                    authorize=authorize, checkpoint=lambda: max(checkpoint, _release_ci(cwd, facts).get('id', 0)),
                    allowed=allowed, prior=prior, operator=operator)
        return {**facts, 'ready': False, 'state': 'awaiting_ready_release_ci', 'draft': False}
    if ready_only:
        gh._require(pr.get('draft') is False, 'GitHub did not confirm Ready.')
        return {**facts, 'ready': False, 'state': 'awaiting_ready_release_ci', 'draft': False}
    candidate = landing_gate.CandidateCI(cwd, facts, _release_ci, check_ci_tree)
    run, pending = landing_gate.ready_ci(snapshot, candidate, prior, pr, _evolis_checks)
    if pending is not None:
        return pending
    if not isinstance(run, dict):
        raise WorkspaceError('Missing verified Ready check.')
    check_ci_tree(cwd, facts, run)
    current = read_pr()
    gh._require(current.get('mergeable_state') == 'clean' and current.get('draft') is False and allowed(),
                'Candidate or authorization changed before merge.')
    _close_superseded(snapshot, cwd, facts, authorize, 'merge')
    gh._require(approval(snapshot, 'merge', facts) is None, 'Merge authorization expired before merging.')
    authorize(reserve=True, write_key='merge:' + head)
    def retry():
        pin = landing_gate.ready_pin(facts, checkpoint, run) if prior else None
        gh._require(_evolis_checks(cwd, facts, ready_after=checkpoint, ready=pin) and allowed(), 'Merge retry denied.')
        authorize(reserve=True, write_key='merge-retry:' + head)
    merge_with_readback(lambda: gh._merge_exact(cwd, f'repos/{repo}/pulls/{number}', head), read_pr, retry)
    return _DirectLanding(run)

def _origin(snapshot, cwd):
    url, repository = github_origin(cwd)
    expected = (snapshot.get('execution_scope') or {}).get('repository')
    gh._require(repository == EVOLIS_REPO and (expected is None or expected == repository),
                'This promotion uses the Evolis release policy only in its registered repository.')
    gh._origin(cwd, url)
    return repository

def execute(root: Path | None, snapshot: dict[str, Any], cwd: Path, tool: str, args: dict[str, Any],
            authorize: Callable[..., None], *, store: object | None = None) -> dict[str, Any]:
    repository = _origin(snapshot, cwd)
    if tool == PREPARE:
        pinned_run = promotion_review.pinned_source(snapshot)
        expected_args = train_binding.prepare_arguments(pinned_run)
        gh._require(args.keys() in expected_args and isinstance(args.get('target'), str),
                    'Supply target alone for an issue-backed Run; otherwise supply source_branch or source_run_id plus target.')
        source, source_commit = args.get('source_branch'), None
        source_run = pinned_run or args.get('source_run_id')
        if source_run is not None:
            source, source_commit = from_run(store, repository, source_run)
        authorize()
        return train_binding.prepare_selected(cwd, args, (root, snapshot.get('run_id'), pinned_run, authorize),
                                               lambda: prepare(cwd, repository, source, args['target'],
                                                               source_commit=source_commit))
    plan, authorize, raw_authorize = train_rollback.promotion_authorizers(
        root, snapshot, prior(snapshot, PREPARE), authorize)
    revisions = train_binding.check_revision(plan, _revisions(snapshot))
    if tool != LAND:
        for _, superseded in revisions:
            _require_unmerged(cwd, superseded)
    if tool == REVIEW:
        from .promotion_review import review
        return review(root, snapshot, cwd, prior(snapshot, VERIFY), args, authorize)
    stage = landing_gate.PromotionStage(root, snapshot, cwd, authorize, plan, revisions, raw_authorize)
    if tool == VERIFY:
        return _verify_stage(stage, args, repository)
    return _land_stage(stage, tool, args)

def _verify_stage(stage, args, repository):
    snapshot, cwd, plan, revisions = stage.snapshot, stage.cwd, stage.plan, stage.revisions
    if 'review' in snapshot.get('task_states', {}):
        from .promotion_review import issue_for, reviewer_for
        reviewer_for(issue_for(snapshot))
    number, debugging, publishing, revise = landing_gate.verify_options(args, revisions, gh._require)
    if revisions:
        plan = _revision_plan(snapshot, cwd, plan, revisions, create=revise)
        if revise:
            return plan
    head, tree = validate_head(cwd, plan)
    if revisions:
        gh._require(head != plan['start_sha'] and ancestor(cwd, plan['start_sha'], head),
                    'Commit a new candidate on top of the superseded head before testing.')
    if not args or debugging:
        test_candidate(cwd, head, **({'debug': True} if debugging else {}))
        gh._require(validate_head(cwd, plan) == (head, tree), 'Candidate changed during tests.')
        return {**plan, 'ready': False, 'state': 'local_tests_passed', 'head_sha': head, 'tree_sha': tree,
                'test_command': list(DEBUG_TEST_COMMAND if debugging else TEST_COMMAND)}
    tested = landing_gate.tested_candidate(stage, plan, VERIFY, STAGES[VERIFY], (head, tree))
    if tested is None:
        raise WorkspaceError('Run the full suite for this exact candidate before binding the Draft.')
    if publishing:
        resolution = publish_draft(snapshot, cwd, tested, stage.authorize, revised=bool(revisions))
        if isinstance(resolution, dict):
            return resolution
        number = resolution
    else:
        train_binding.reconcile_publish(snapshot, tested, draft=True)
    pr = pr_facts(cwd, plan, head, number)
    gh._require(pr.get('state') == 'open' and pr.get('merged') is False
                and train_binding.draft_matches(plan, revisions, pr), 'Expected an open, eligible promotion PR.')
    gh._require(gh._remote(cwd, f"refs/heads/{plan['branch']}") == head, 'Remote source ref is not the tested head.')
    return {**tested, 'ready': True, 'state': 'pr_verified', 'pr_number': number,
            'pr_url': f'https://github.com/{repository}/pull/{number}',
            'policy': {'repository': repository, 'base_branch': plan['base_branch']}}

def _land_stage(stage, tool, args):
    from ..development.builtin_pipeline import _release_ci
    from ..development.landing import ready_blocker
    root, snapshot, cwd, authorize = stage.root, stage.snapshot, stage.cwd, stage.authorize
    revisions = stage.revisions
    merge = args == {'merge': True} and args.get('merge') is True
    ready_only = args == {'retry_ready': True} and args.get('retry_ready') is True
    gh._require(tool == LAND and (not args or merge or ready_only),
                'Use empty args for readback, merge=true for controlled landing, or retry_ready=true for an operator Ready request.')
    facts = prior(snapshot, VERIFY)
    if 'review' in snapshot.get('task_states', {}):
        reviewed = prior(snapshot, REVIEW)
        gh._require(reviewed.get('verdict') == 'PASS' and all(
            reviewed.get(key) == facts[key] for key in ('pr_number', 'pr_url', 'head_sha', 'base_sha', 'tree_sha')),
            'Landing requires an independent PASS for this exact promotion candidate.')
    plan = facts if revisions else stage.plan  # Revisions pin the fresh branch and refreshed base.
    head = facts['head_sha']
    pr = pr_facts(cwd, plan, head, facts['pr_number'])
    if pr.get('merged') is not True:
        for _, superseded in revisions:
            _require_unmerged(cwd, superseded)
    candidate = landing_gate.CandidateCI(cwd, facts, _release_ci, check_ci_tree)
    run = None
    if ready_only:
        pending = land_direct(root, snapshot, cwd, facts, pr, authorize, ready_only=True)
        if not isinstance(pending, dict):
            raise WorkspaceError('Ready-only request cannot authorize a merge.')
        return pending
    if pending := landing_gate.ready_readback(snapshot, facts, args, pr, ready_blocker):
        return pending
    if merge and pr.get('merged') is not True:
        if pending := landing_gate.draft_ci_status(snapshot, candidate, LAND):
            return pending
        outcome = land_direct(root, snapshot, cwd, facts, pr, authorize)
        if not isinstance(outcome, _DirectLanding):
            return outcome
        run = outcome.release_ci
        pr = pr_facts(cwd, plan, head, facts['pr_number'])
    return _finish_landing(stage, candidate, plan, pr, run)

def _finish_landing(stage, candidate, plan, pr, run):
    root, snapshot, cwd, facts = stage.root, stage.snapshot, stage.cwd, candidate.facts
    pending = landing_gate.landing_ci_status(candidate, pr, run, _matches_ci_tree)
    if pending is not None:
        return pending
    merged = _verified_merge(cwd, plan, facts, pr, stage.revisions)
    fixed = tag_commit(cwd, plan['version'])
    if pending := landing_gate.fixed_tag_status(snapshot, facts, merged, plan['version'], fixed):
        return pending
    gh._require(fixed == merged, 'Fixed tag points to a different version candidate.')
    return train_rollback.complete_landing(root, snapshot, cwd, (facts, merged, plan),
                                           (stage.raw_authorize, approval, tag_commit))

def _verified_merge(cwd, plan, facts, pr, revisions):
    """Verify the exact merge tree and ordered parents before checking its fixed tag."""
    head, base = facts['head_sha'], facts['base_sha']
    merged = pr.get('merge_commit_sha')
    if not isinstance(merged, str) or not gh._OID.fullmatch(merged):
        raise WorkspaceError('Missing exact merge commit.')
    _git(cwd, 'fetch', '--no-tags', 'origin', f"refs/heads/{plan['base_branch']}")
    tip = _git(cwd, 'rev-parse', 'FETCH_HEAD^{commit}')
    gh._require(ancestor(cwd, merged, tip) and _git(cwd, 'show', '-s', '--format=%P', merged).split() == [base, head]
                and _git(cwd, 'rev-parse', merged + '^{tree}') == facts['tree_sha'],
                'Merge commit does not reproduce the tested tree and ordered parents.')
    _check_superseded_landing(cwd, revisions, facts, pr, merged)
    check_source(cwd, plan)
    return merged
