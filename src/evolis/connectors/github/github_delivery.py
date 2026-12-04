"""One reviewed GitHub candidate per Run, with Multica handoff and safe cleanup."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import time
from tempfile import TemporaryDirectory
from urllib.parse import urlencode

from ...adapters.hermes.child_env import generic_child_env
from ..multica.multica_intake import _git_scopes, _repo, _settings as multica_settings, _uuid, binding
from ...core.config.project_context import GITHUB_TOKEN_PREFIX, github_token_reference
from ..git.workspace import WorkspaceError, _git, _identity

PREPARE = 'evolis_github_prepare'
CANDIDATE = 'evolis_github_candidate'
PUSH = 'evolis_github_push'
DRAFT = 'evolis_github_draft'
REQUEST = 'evolis_multica_review_request'
REVIEW = 'evolis_multica_review_read'
REVIEW_AWAIT = 'evolis_multica_review_await'
UPLOAD_WORKFLOW = 'multica-github-upload'
REVIEW_ACTIVE = frozenset(('queued', 'dispatched', 'running', 'waiting_local_directory'))
REVIEW_TERMINAL = frozenset(('completed', 'failed', 'cancelled', 'canceled', 'interrupted', 'timed_out', 'timeout', 'terminated'))
REVIEW_UNCONFIRMED = 'review_run_unconfirmed'
REVIEW_AMBIGUOUS = 'review_run_ambiguous'
LANDED = 'evolis_github_verify_merge'
CLEANUP = 'evolis_github_cleanup'
STAGES = {'prepare': PREPARE, 'develop': CANDIDATE, 'publish': DRAFT, 'review': REVIEW, 'merge': LANDED, 'cleanup': CLEANUP}
TOOLS = frozenset((*STAGES.values(), PUSH, REQUEST))
_OID = re.compile('[0-9a-f]{40}')  # GitHub's supported repository object format.
_BRANCH = re.compile('[A-Za-z0-9][A-Za-z0-9_./-]{0,179}')
_PROJECT_GITHUB_REF = ContextVar('evolis_project_github_ref', default=None)


@contextmanager
def project_github_scope(snapshot):
    context = (snapshot.get('execution_scope') or {}).get('project_context') or {}
    ref = context.get('github_token_ref')
    if ref is not None and not github_token_reference(ref):
        raise WorkspaceError('Invalid frozen GitHub credential reference.')
    marker = _PROJECT_GITHUB_REF.set(ref)
    try:
        yield
    finally:
        _PROJECT_GITHUB_REF.reset(marker)


def _require(ok, message):
    if not ok:
        raise WorkspaceError(message)


def _policy(root):
    try:
        config = json.loads((root / 'evolis/github-delivery.json').read_text(encoding='utf-8-sig'))
    except (OSError, ValueError) as exc:
        raise WorkspaceError('Missing or invalid Profile evolis/github-delivery.json.') from exc
    common = {'repository', 'base_branch'}
    required = common | {'reviewer_id'}
    _require(isinstance(config, dict) and config.keys() in (required, required | {'smoke_merge'}, common | {'smoke_push'})
             and _repo(config['repository']) and ('reviewer_id' not in config or _uuid(config['reviewer_id']))
             and isinstance(config['base_branch'], str) and _BRANCH.fullmatch(config['base_branch'])
             and not config['base_branch'].startswith('evolis/runs/'), 'Invalid GitHub delivery policy.')
    if 'smoke_merge' in config:
        smoke = config['smoke_merge']
        _require(re.fullmatch(r'test/evolis-smoke-[0-9]{8}-[0-9]{6}(?:-[0-9]+)?', config['base_branch'])
                 and isinstance(smoke, dict) and smoke.keys() == {'workspace_id', 'issue_id', 'base_sha', 'empty_file'}
                 and _uuid(smoke['workspace_id']) and _uuid(smoke['issue_id'])
                 and isinstance(smoke['base_sha'], str) and _OID.fullmatch(smoke['base_sha'])
                 and isinstance(smoke['empty_file'], str) and re.fullmatch(r'evolis-smoke-[a-z0-9-]{1,60}\.txt', smoke['empty_file']),
                 'Automatic merge is limited to a pinned, isolated empty-file smoke fixture.')
    if 'smoke_push' in config:
        smoke = config['smoke_push']
        _require(re.fullmatch(r'test/evolis-(?:smoke|await|upload)-[0-9]{8}-[0-9]{6}', config['base_branch'])
                 and isinstance(smoke, dict) and smoke.keys() == {'workspace_id', 'issue_id', 'base_sha', 'empty_file'}
                 and _uuid(smoke['workspace_id']) and _uuid(smoke['issue_id'])
                 and isinstance(smoke['base_sha'], str) and _OID.fullmatch(smoke['base_sha'])
                 and isinstance(smoke['empty_file'], str) and re.fullmatch(r'evolis-(?:smoke|await|upload)-[a-z0-9-]{1,60}\.txt', smoke['empty_file']),
                 'Upload-only smoke is limited to a pinned, isolated empty-file fixture.')
    return config


def _receipt(snapshot, tool, *, accepted=False, allow_pending=False):
    selected = {d['metadata'].get('call_id') for d in snapshot['decisions']
                if d['kind'] == 'checkout' and d.get('to') == 'S'} if accepted else None
    for d in reversed(snapshot['decisions']):
        if (d['kind'] == 'task_tool_finished' and d.get('tool_name') == tool and d.get('status') == 'ok'
                and not (d.get('late_after_stop') or d.get('late_after_takeover'))
                and (d['result'].get('ready') is True or allow_pending)
                and (selected is None or d['call_id'] in selected)):
            return d['result']
    raise WorkspaceError('The required earlier delivery receipt is missing.')


def _prior_write(snapshot, tool):
    return any(d['kind'] == 'delivery_write_intent' and d.get('tool_name') == tool for d in snapshot['decisions'])


def push_retry_of(snapshot, scope, claim_id, binding_id):
    """Permit one create-only retry after a classified, settled push failure."""
    rows = snapshot['decisions']
    intents = [d for d in rows if d['kind'] == 'delivery_write_intent' and d.get('tool_name') == PUSH]
    if len(intents) != 1:
        return None
    first = intents[0]
    if (first.get('claim_id'), first.get('binding_id'), first.get('push_scope')) != (claim_id, binding_id, scope):
        return None
    if first.get('stop_revision') != snapshot['control'].get('stop_revision'):
        return None
    call_id = first['call_id']
    return next((call_id for d in rows if d['kind'] == 'task_tool_finished' and d.get('call_id') == call_id
                 and d.get('status') == 'error' and not (d.get('late_after_stop') or d.get('late_after_takeover'))
                 and d.get('git_failure', {}).get('command') == 'push'
                 and d['git_failure'].get('kind') in ('spawn', 'timeout')), None)


def _absent(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


def cleanup_recovery_source(snapshot, *, tool=CLEANUP, removed_now=False):
    """Use the bound source for readback only, after a recorded removal attempt."""
    workspace = snapshot['workspace']
    path = Path(workspace['worktree'])
    if not (removed_now or _prior_write(snapshot, tool)) or not _absent(path):
        return None
    repo = Path(workspace['repo_dir'])
    common = Path(workspace['git_common_dir'])
    try:
        valid = repo.resolve(strict=True) == repo and _identity(repo)[0] == common
    except (OSError, RuntimeError):
        valid = False
    _require(valid, 'Original source repository identity no longer matches.')
    git_dir = Path(workspace['git_dir'])
    _require(git_dir.parent == common / 'worktrees' and _absent(git_dir),
             'Original worktree is missing but still has Git metadata; manual inspection required.')
    entries = _git(repo, 'worktree', 'list', '--porcelain', '-z').split('\0')
    _require(f'worktree {path}' not in entries, 'Original worktree still registered; manual inspection required.')
    return repo


def cli_environment(executable, child_env=None):
    env = {key: value for key, value in generic_child_env(child_env).items()
           if not key.upper().startswith(GITHUB_TOKEN_PREFIX)}
    env.update(GH_PROMPT_DISABLED='1', GH_NO_UPDATE_NOTIFIER='1')
    if executable == 'gh' and (ref := _PROJECT_GITHUB_REF.get()) is not None:
        token = os.environ.get(ref)
        if not token or not token.isascii() or any(c.isspace() or not c.isprintable() for c in token):
            raise WorkspaceError('The frozen GitHub credential reference is unavailable.')
        for key in list(env):
            if key.upper() in ('GH_TOKEN', 'GITHUB_TOKEN', 'GH_ENTERPRISE_TOKEN', 'GITHUB_ENTERPRISE_TOKEN'):
                del env[key]
        env['GH_TOKEN'] = token
    return env


_BACKOFF = (0.25, 0.5)
READY_ATTEMPTS = len(_BACKOFF) + 1
_PERMANENT = re.compile(r'\b(?:401|403|404|407|422)\b|unauthorized|forbidden|permission denied|'
                        r'bad credentials|authentication failed|certificate verify failed|'
                        r'x509: certificate|protected branch|resource not accessible', re.I)
_TRANSIENT = re.compile(r'(?:HTTP\s+|status(?: code)?[=: ]+|\()(?:500|502|503|504)\b|'
                        r'connection (?:reset|closed|refused)|timed out|timeout|\bEOF\b|'
                        r'TLS handshake|SSL_ERROR_SYSCALL|temporary failure|could not resolve|'
                        r'no such host|network is unreachable|internal server error|bad gateway|'
                        r'service unavailable|gateway timeout|something went wrong while executing your query', re.I)


class TransientNetworkError(WorkspaceError):
    """A redacted remote transport or service failure."""


class ReadyTransitionError(WorkspaceError):
    """GitHub did not confirm a Ready mutation."""


def transient_remote(exc):
    if isinstance(exc, (subprocess.TimeoutExpired, ConnectionError)):
        return True
    text = getattr(exc, 'stderr', '') or ''
    if isinstance(text, bytes):
        text = text.decode('utf-8', errors='replace')
    return not _PERMANENT.search(text) and bool(_TRANSIENT.search(text))


def remote_read(operation):
    for delay in (*_BACKOFF, None):
        try:
            return operation()
        except TransientNetworkError:
            if delay is None:
                raise
        time.sleep(delay)


def _cli(cmd, label, cwd, data=None, *, child_env=None):
    env = cli_environment(cmd[0], child_env)
    try:
        payload = None if data is None else data.encode('utf-8')
        result = subprocess.run(cmd, cwd=cwd, env=env, input=payload, capture_output=True,
                                check=True, timeout=30)
        return json.loads(result.stdout.decode('utf-8-sig'))
    except (OSError, UnicodeError, ValueError, subprocess.SubprocessError) as exc:
        error = (TransientNetworkError(f'{label}: transient network or service failure.') if transient_remote(exc)
                 else WorkspaceError(f'{label} failed or did not return JSON. Do not repeat an unknown remote write.'))
    raise error


def _gh(cwd, path, *, body=None):
    def request():
        return _cli(['gh', 'api', '--hostname', 'github.com', '--method', 'GET' if body is None else 'POST', path,
                     *([] if body is None else ['--input', '-'])], 'GitHub API', cwd,
                    data=None if body is None else json.dumps(body, ensure_ascii=True))
    return remote_read(request) if body is None else request()


def _ready_for_review(cwd, node_id):
    try:
        result = _cli(['gh', 'api', '--hostname', 'github.com', '--method', 'POST', 'graphql', '--input', '-'],
                      'GitHub Ready transition', cwd, data=json.dumps({
                          'query': 'mutation($id:ID!){markPullRequestReadyForReview(input:{pullRequestId:$id}){pullRequest{id isDraft}}}',
                          'variables': {'id': node_id}}))
    except TransientNetworkError:
        raise
    except WorkspaceError:
        raise ReadyTransitionError('GitHub rejected or did not confirm Ready. Check permissions and PR state.') from None
    errors = result.get('errors') if isinstance(result, dict) else None
    data = (result.get('data') or {}) if isinstance(result, dict) else {}
    pull = ((data.get('markPullRequestReadyForReview') or {}).get('pullRequest')
            if isinstance(data, dict) else None)
    if pull == {'id': node_id, 'isDraft': False} and not errors:
        return
    if isinstance(errors, list) and errors and all(isinstance(row, dict) and (
            str(row.get('type', '')).upper() in {'INTERNAL', 'INTERNAL_SERVER_ERROR', 'SERVICE_UNAVAILABLE'}
            or (not _PERMANENT.search(str(row.get('message', '')))
                and _TRANSIENT.search(str(row.get('message', ''))))) for row in errors):
        raise TransientNetworkError('GitHub Ready transition: transient GraphQL failure.')
    raise ReadyTransitionError('GitHub rejected or did not confirm Ready. Check permissions and PR state.')


def _merge_exact(cwd, path, head):
    return _cli(['gh', 'api', '--hostname', 'github.com', '--method', 'PUT', path + '/merge', '--input', '-'],
                'GitHub exact-head merge', cwd, data=json.dumps({'sha': head, 'merge_method': 'merge'}))


def _origin(cwd, url):
    for options in (('config', '--get-all', 'remote.origin.url'), ('remote', 'get-url', '--all', 'origin'),
                    ('remote', 'get-url', '--push', '--all', 'origin')):
        _require(_git(cwd, *options) == url, 'GitHub delivery requires the exact configured HTTPS origin for fetch and push.')


def _ref(cwd, name):
    ref = 'refs/heads/' + name
    _git(cwd, 'check-ref-format', ref)
    return ref


def _remote(cwd, ref):
    row = _git(cwd, 'ls-remote', '--refs', 'origin', ref)
    if not row:
        return None
    oid, sep, remote_ref = row.partition('\t')
    _require(sep and remote_ref == ref and _OID.fullmatch(oid), 'GitHub did not return one exact branch ref.')
    return oid


def _pr(result, policy, branch, head):
    number = result.get('number') if isinstance(result, dict) else None
    _require(type(number) is int and number > 0, 'GitHub did not return a PR number.')
    repo = policy['repository']
    base, source = result.get('base') or {}, result.get('head') or {}
    _require(base.get('ref') == policy['base_branch'] and source.get('ref') == branch and source.get('sha') == head
             and all((x.get('repo') or {}).get('full_name') == repo for x in (base, source)),
             'PR repository, target branch or head no longer matches the Run.')
    return number


def _find_pr(cwd, policy, branch, head, *, create, issue, run_id, require_live):
    repo = policy['repository']
    path = f'repos/{repo}/pulls'
    rows = _gh(cwd, path + '?' + urlencode({'state': 'all', 'head': repo.split('/')[0] + ':' + branch,
                                            'base': policy['base_branch'], 'per_page': 100}))
    _require(isinstance(rows, list) and len(rows) <= 1, 'PR lookup is inconsistent; no new PR was opened.')
    marker = f'Evolis Run: {run_id}\nMultica: {issue["issue_id"]}\n\n{head}'
    if not rows:
        _require(create, 'Earlier Draft creation is unconfirmed; reconcile the original branch on GitHub. No repost.')
        tag = issue['identifier'] if re.fullmatch('[A-Z0-9]+-[0-9]+', issue['identifier']) else issue['issue_id']
        require_live(reserve=True)
        created = _gh(cwd, path, body={'title': f'{tag}: Evolis delivery', 'draft': True,
                                     'base': policy['base_branch'], 'head': branch,
                                     'maintainer_can_modify': False,
                                     'body': marker})
        number = _pr(created, policy, branch, head)
    else:
        number = _pr(rows[0], policy, branch, head)
    verified = _gh(cwd, f'{path}/{number}')
    _require(_pr(verified, policy, branch, head) == number and verified.get('draft') is True
             and verified.get('state') == 'open' and isinstance(verified.get('body'), str)
             and verified['body'].strip() == marker, 'The exact open Draft PR could not be verified.')
    return {'ready': True, 'pr_number': number, 'pr_url': f'https://github.com/{repo}/pull/{number}', 'head_sha': head}


def _multica(root, cwd, issue):
    from ..multica.multica_integration import _load, command_for_bound
    if issue.get('connection') or _load(root) is not None:
        _git_scopes(cwd, [issue])
        command, env = command_for_bound(root, issue)
        return _MulticaCommand([*command, '--workspace-id', issue['workspace_id'], 'issue', 'comment'], env)
    scopes, command = multica_settings(root)
    _require('--server-url' in command and any(s['workspace_id'] == issue['workspace_id']
             and s['project_id'] == issue['project_id'] for s in _git_scopes(cwd, scopes)),
             'The original Multica issue is outside the current delivery scope.')
    return [*command, '--workspace-id', issue['workspace_id'], 'issue', 'comment']


class _MulticaCommand(list):
    def __init__(self, argv, env):
        super().__init__(argv)
        self.env = env


def _multica_cli(command, argv, label, cwd, **kwargs):
    child_env = getattr(command, 'env', None)
    if child_env is not None:
        kwargs['child_env'] = child_env
    return _cli(argv, label, cwd, **kwargs)


def _comments(command, cwd, issue, *filters):
    rows = _multica_cli(command, [*command, 'list', issue['issue_id'], *filters, '--output', 'json'],
                        'Multica comment read', cwd)
    _require(isinstance(rows, list) and all(isinstance(r, dict) for r in rows), 'Unexpected Multica comments response.')
    return [r for r in rows if r.get('issue_id') == issue['issue_id'] and _uuid(r.get('id'))]


def _review_runs(command, cwd, issue, trigger, reviewer):
    rows = _multica_cli(command, [*command[:-1], 'runs', issue['issue_id'], '--output', 'json'],
                        'Multica reviewer Run read', cwd)
    _require(isinstance(rows, list) and all(isinstance(r, dict) for r in rows), 'Unexpected Multica runs response.')
    return [r for r in rows if r.get('trigger_comment_id') == trigger and r.get('agent_id') == reviewer
            and r.get('issue_id') == issue['issue_id'] and r.get('workspace_id') == issue['workspace_id']]


def _failure_time(row):
    for field in ('created_at', 'started_at', 'completed_at', 'finished_at'):
        value = row.get(field)
        if isinstance(value, str) and len(value) <= 64:
            try:
                stamp = datetime.fromisoformat(value[:-1] + '+00:00' if value.endswith('Z') else value)
                if stamp.utcoffset() is not None:
                    return stamp.astimezone(timezone.utc)
            except (ValueError, OverflowError):
                pass
    return None


def _select_review_run(rows, *, pinned_id=None):
    """Select from scope-checked execution history without trusting replies.

    A prior execution ID anchors the history; it cannot break a tie or be
    replaced by a response in which it is missing.
    """
    ids = set()
    active, completed = [], []
    for row in rows:
        run_id, status = row.get('id'), row.get('status')
        if (not _uuid(run_id) or run_id in ids or not isinstance(status, str)
                or (status not in REVIEW_ACTIVE and status not in REVIEW_TERMINAL)):
            return REVIEW_UNCONFIRMED, None
        ids.add(run_id)
        if status in REVIEW_ACTIVE:
            active.append(row)
        elif status == 'completed':
            completed.append(row)
    if not rows or (pinned_id is not None and (not _uuid(pinned_id) or pinned_id not in ids)):
        return REVIEW_UNCONFIRMED, None
    candidates = active or completed
    if len(candidates) > 1:
        return REVIEW_AMBIGUOUS, None
    if candidates:
        return None, candidates[0]
    # Compare execution timestamps when available. With missing timestamps
    # or ties, the CLI's documented full-history order is newest first.
    timestamps = [(i, stamp) for i, row in enumerate(rows) if (stamp := _failure_time(row)) is not None]
    if len(timestamps) == len(rows):
        index, _ = max(timestamps, key=lambda pair: pair[1])
        return None, rows[index]
    return None, rows[0]


def _review_pin(snapshot, trigger, head, *, fallback=None):
    for decision in reversed(snapshot['decisions']):
        if decision['kind'] == 'external_operation_finished' and decision.get('task_name') == 'review':
            result = decision['result']
            if result.get('trigger_comment_id') == trigger and result.get('head_sha') == head:
                return result.get('review_run_id') or decision.get('target', {}).get('review_run_id') or fallback
    return fallback


def review_wait_target(root, snapshot, task, claim, call_id):
    from ...core.session_binding import ControlDenied
    owner = snapshot['control']['binding']['binding_id']
    from ...workflows.development import builtin_pipeline as pipeline
    bundled = pipeline.enabled(snapshot)
    from ...workflows.release_promote import release_promotion as promotion
    promoting = snapshot['definition']['id'] == promotion.WORKFLOW and task == 'review'
    request_tool = promotion.REVIEW if promoting else pipeline.REVIEW if bundled else REQUEST
    receipt = next((d for d in snapshot['decisions'] if d['kind'] == 'task_tool_finished'
                    and d.get('tool_name') == request_tool and d.get('call_id') == call_id
                    and d.get('task_name') == task and d.get('claim_id') == claim and d.get('binding_id') == owner
                    and d.get('status') == 'ok' and not (d.get('late_after_stop') or d.get('late_after_takeover'))), None)
    facts = (receipt or {}).get('result', {})
    identified = _uuid(facts.get('review_run_id'))
    pending = facts.get('state') == 'review_run_unconfirmed' and not facts.get('review_run_id')
    if not _uuid(facts.get('trigger_comment_id')) or not (identified or pending):
        raise ControlDenied('Await requires a verified review-request thread from this claim.')
    if promoting:
        from ...workflows.release_promote.promotion_review import IDENTITY, issue_for, reviewer_for
        issue = issue_for(snapshot)
        verified = promotion.prior(snapshot, promotion.VERIFY)
        reviewer = reviewer_for(issue, facts.get('backup') is True)
        _require(facts.get('state') in ('review_in_progress', REVIEW_UNCONFIRMED)
                 and all(facts.get(k) == verified.get(k) for k in IDENTITY)
                 and all(facts.get(k) == issue.get(k) for k in ('workspace_id', 'issue_id'))
                 and facts.get('reviewer_id') == reviewer, 'Promotion review identity changed.')
        if facts.get('backup') is not True:
            _require(not any(r.get('kind') == 'delivery_write_intent' and r.get('tool_name') == promotion.REVIEW
                             and r.get('write_key') == 'multica-review-backup:' + facts['head_sha']
                             for r in snapshot['decisions']), 'Primary review has been superseded.')
        return {**{k: facts.get(k) for k in ('review_run_id', 'trigger_comment_id', 'head_sha',
                                            'workspace_id', 'issue_id', 'pr_number')},
                'reviewer_id': reviewer, 'request_call_id': call_id}
    if bundled:
        issue = binding(snapshot)
        if not issue or any(facts.get(k) != issue[k] for k in ('workspace_id', 'issue_id')):
            raise ControlDenied('Await requires the original bound Multica issue.')
        reviewer = pipeline.configured_reviewer(root, snapshot)
        _require(reviewer == facts.get('reviewer_id') and facts.get('head_sha') == pipeline.current_head(snapshot),
                 'Bundled development review identity changed.')
        return {**{k: facts.get(k) for k in ('review_run_id', 'trigger_comment_id', 'head_sha', 'workspace_id', 'issue_id')},
                'reviewer_id': reviewer, 'request_call_id': call_id, 'pr_number': facts['pr_number']}
    from ...workflows.development import development_delivery as development
    if snapshot['definition']['id'] == development.WORKFLOW:
        issue = binding(snapshot)
        policy = development._policy(root, issue)
        intake = _receipt(snapshot, development.ACCEPT, accepted=True)
        _, command = multica_settings(root)
        connection = sha256(json.dumps(command, ensure_ascii=True).encode('ascii')).hexdigest()
        _require(intake['policy'] == policy and intake['connection'] == connection and
                 facts['head_sha'] == development._published(snapshot)['head_sha'], 'Development review identity changed.')
        return {**{k: facts.get(k) for k in ('review_run_id', 'trigger_comment_id', 'head_sha')},
                'reviewer_id': policy['reviewer_id'], 'workspace_id': policy['workspace_id'],
                'issue_id': policy['issue_id'], 'request_call_id': call_id}
    policy = _policy(root)
    prepared = _receipt(snapshot, PREPARE, accepted=True)
    _, command = multica_settings(root)
    connection = sha256(json.dumps(command, ensure_ascii=True).encode('ascii')).hexdigest()
    published = _receipt(snapshot, DRAFT, accepted=True)
    _require(prepared['policy'] == policy and prepared['multica_connection'] == connection
             and facts.get('head_sha') == published['head_sha'], 'Delivery identity changed before Await.')
    issue = binding(snapshot)
    return {**{k: facts.get(k) for k in ('review_run_id', 'trigger_comment_id', 'head_sha')}, 'reviewer_id': policy['reviewer_id'],
            'workspace_id': issue['workspace_id'], 'issue_id': issue['issue_id'], 'request_call_id': call_id}


def observe_review(root, snapshot, target):
    from ..multica.trajectory_multica import record_child_span
    from ..git.workspace import bound_worktree
    current = review_wait_target(root, snapshot, 'review', snapshot['control']['claims']['review']['claim_id'],
                                 target['request_call_id'])
    if current != target:
        return None
    from ...workflows.release_promote import release_promotion as promotion
    if snapshot['definition']['id'] == promotion.WORKFLOW:
        from ...workflows.release_promote.promotion_review import issue_for
        issue = issue_for(snapshot)
    else:
        issue = binding(snapshot)
    cwd = bound_worktree(snapshot['workspace'], None)
    command = _multica(root, cwd, issue)
    rows = _review_runs(command, cwd, issue, target['trigger_comment_id'], target['reviewer_id'])
    state, selected = _select_review_run(rows, pinned_id=target['review_run_id'])
    if state == REVIEW_AMBIGUOUS:
        return {**target, 'review_run_id': None, 'review_status': 'ambiguous', 'state': state}
    if selected is None:
        return None
    status = selected['status']
    if status in REVIEW_TERMINAL:
        record_child_span(root, snapshot, 'review', selected)
        # Provider completion wakes the reviewer read. It is deliberately not an acceptance receipt.
        return {**target, 'review_run_id': selected['id'], 'review_status': status}
    return None


def _review(root, cwd, snapshot, policy, issue, branch, tool, require_live):
    from ..multica.trajectory_multica import record_child_span
    published = _receipt(snapshot, DRAFT, accepted=True)
    number, head = published['pr_number'], published['head_sha']
    live = _gh(cwd, f'repos/{policy["repository"]}/pulls/{number}')
    _require(_pr(live, policy, branch, head) == number and live.get('state') == 'open' and live.get('draft') is True,
             'Only the exact open Draft PR can be reviewed.')
    reviewer = policy['reviewer_id']
    marker = f'Evolis-Run: {snapshot["run_id"]}'
    request = (f'[@Reviewer](mention://agent/{reviewer})\n{marker}\n'
               f'{published["pr_url"]}\n{head}\n'
               'Please independently review only this exact head. Do not modify the PR or issue. '
               f'Reply directly with `PASS {head}` on its own line and a separate `Evidence: <verification>` line.')
    command = _multica(root, cwd, issue)
    pinned_id = None
    if tool == REQUEST:
        rows = _comments(command, cwd, issue, '--roots-only', '--full')
        matches = [r['id'] for r in rows if r.get('parent_id') is None and r.get('content') == request]
        _require(len(matches) <= 1, 'More than one matching review request; no repost.')
        if not matches:
            _require(not _prior_write(snapshot, REQUEST), 'Earlier review request is unconfirmed; reconcile the original thread. No repost.')
            require_live(reserve=True)
            reply = _multica_cli(command, [*command, 'add', issue['issue_id'], '--content-stdin', '--output', 'json'],
                                 'Multica review request', cwd, data=request)
            _require(isinstance(reply, dict) and _uuid(reply.get('id')), 'Review request returned no verified comment ID.')
            matches = [reply['id']]
        trigger = matches[0]
    else:
        prior = _receipt(snapshot, REQUEST, allow_pending=True)
        _require(prior['head_sha'] == head, 'The current candidate needs its own review request.')
        trigger = prior['trigger_comment_id']
        pinned_id = _review_pin(snapshot, trigger, head, fallback=prior.get('review_run_id'))
    rows = _comments(command, cwd, issue, '--thread', trigger, '--full')
    _require(len([r for r in rows if r['id'] == trigger and r.get('content') == request]) == 1,
             'The original review request could not be read back.')
    matches = _review_runs(command, cwd, issue, trigger, reviewer)
    facts = {'trigger_comment_id': trigger, 'head_sha': head}
    state, selected = _select_review_run(matches, pinned_id=pinned_id)
    if selected is None:
        return {'ready': False, 'state': state, **facts}
    review_id, status = selected['id'], selected['status']
    record_child_span(root, snapshot, 'review', selected)
    facts.update(review_run_id=review_id, review_status=status)
    if status in REVIEW_TERMINAL and status != 'completed':
        return {'ready': False, 'state': 'review_run_not_successful', **facts}
    if tool == REQUEST:
        return {'ready': True, **facts}
    if status in REVIEW_ACTIVE:
        return {'ready': False, 'state': 'review_in_progress', **facts}
    replies = [r for r in rows if r.get('parent_id') == trigger and r.get('author_type') == 'agent'
               and r.get('author_id') == reviewer and r.get('source_task_id') == review_id]
    verdict = f'PASS {head}'
    if len(replies) != 1 or not isinstance(content := replies[0].get('content'), str):
        return {'ready': False, 'state': 'waiting_or_ambiguous', **facts}
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    if (not lines or lines[0] != verdict
            or any(re.match(r'(?:PASS|CHANGES_REQUESTED|FAIL|BLOCKED)\b', line) for line in lines[1:])
            or not any(line.startswith('Evidence:') and line[9:].strip() for line in lines[1:])):
        return {'ready': False, 'state': 'not_approved', **facts}
    return {'ready': True, 'reply_comment_id': replies[0]['id'], 'reviewer_id': reviewer, **facts}


def _landing(cwd, policy, branch, published, prepared, url):
    number, head = published['pr_number'], published['head_sha']
    live = _gh(cwd, f'repos/{policy["repository"]}/pulls/{number}')
    _require(_pr(live, policy, branch, head) == number, 'PR identity no longer matches.')
    merged = live.get('merge_commit_sha')
    if live.get('merged') is not True:
        if live.get('state') == 'open':
            return {'ready': False, 'state': 'awaiting_human_merge', 'pr_url': published['pr_url'],
                    'head_sha': head, 'base_sha': prepared['base_sha']}
        raise WorkspaceError('The PR is closed without a verified merge.')
    _require(live.get('state') == 'closed' and isinstance(merged, str) and _OID.fullmatch(merged),
             'GitHub did not return a verified merge commit.')
    with TemporaryDirectory(prefix='evolis-landing-') as temp:
        _git(temp, 'init', '--quiet', '--bare', '--object-format=sha1')
        _git(temp, 'remote', 'add', 'origin', url)
        _origin(temp, url)
        ref = _ref(temp, policy['base_branch'])
        _git(temp, 'fetch', '--no-tags', 'origin', ref)
        tip = _git(temp, 'rev-parse', '--verify', 'FETCH_HEAD^{commit}')
        _git(temp, 'merge-base', '--is-ancestor', merged, tip)
        parents = _git(temp, 'rev-list', '--parents', '-n', '1', merged).split()
        _require(parents == [merged, prepared['base_sha'], head]
                 and _git(temp, 'rev-parse', merged + '^{tree}') == _git(temp, 'rev-parse', head + '^{tree}'),
                 'Landed Git tree or parents differ from the reviewed candidate. Cleanup refused.')
    return {'ready': True, 'merge_sha': merged, 'target_sha': tip, 'pr_url': published['pr_url'], 'head_sha': head}


def _smoke_candidate(cwd, smoke, head):
    base, path = smoke['base_sha'], smoke['empty_file']
    _require(_git(cwd, 'rev-list', '--parents', '-n', '1', head).split() == [head, base]
             and _git(cwd, 'diff', '--no-renames', '--name-status', base, head) == 'A\t' + path
             and _git(cwd, 'ls-tree', head, '--', path).startswith('100644 blob ')
             and _git(cwd, 'cat-file', '-s', head + ':' + path) == '0',
             'The smoke candidate must add only the policy-pinned empty regular file in one commit.')


def smoke_merge_enabled(root, snapshot):
    try:
        policy = _policy(root)
        issue = binding(snapshot)
        smoke = policy.get('smoke_merge')
        return bool(smoke and issue and all(smoke[k] == issue[k] for k in ('issue_id', 'workspace_id'))
                    and _receipt(snapshot, PREPARE, accepted=True)['policy'] == policy)
    except (WorkspaceError, KeyError):
        return False


def _submit_smoke_merge(cwd, snapshot, policy, branch, published, prepared, url, require_live):
    smoke = policy['smoke_merge']
    head, number = published['head_sha'], published['pr_number']
    repo = policy['repository']
    path = f'repos/{repo}/pulls/{number}'
    base_ref, head_ref = _ref(cwd, policy['base_branch']), _ref(cwd, branch)
    marker = f'Evolis Run: {snapshot["run_id"]}\nMultica: {smoke["issue_id"]}\n\n{head}'
    _smoke_candidate(cwd, smoke, head)

    def current(draft):
        live = _gh(cwd, path)
        _require(_pr(live, policy, branch, head) == number and live.get('state') == 'open'
                 and live.get('draft') is draft and live.get('body', '').strip() == marker
                 and live.get('base', {}).get('sha') == smoke['base_sha']
                 and _remote(cwd, base_ref) == prepared['base_sha'] == smoke['base_sha']
                 and _remote(cwd, head_ref) == head, 'Smoke PR, exact target or head changed; no merge.')
        return live

    if _prior_write(snapshot, LANDED):
        return {'ready': False, 'state': 'smoke_merge_unconfirmed', 'pr_url': published['pr_url'], 'head_sha': head}
    draft = current(True)
    if draft.get('mergeable') is not True:
        return {'ready': False, 'state': 'smoke_merge_not_ready', 'pr_url': published['pr_url'], 'head_sha': head}
    node_id = draft.get('node_id')
    _require(isinstance(node_id, str) and re.fullmatch('[A-Za-z0-9_+/=-]{1,255}', node_id), 'GitHub did not identify the smoke PR node.')
    require_live(reserve=True)
    _ready_for_review(cwd, node_id)
    current(False)
    require_live()
    response = _merge_exact(cwd, path, head)
    _require(isinstance(response, dict) and response.get('merged') is True,
             'GitHub did not confirm the exact-head smoke merge. Read back before further action.')
    return _landing(cwd, policy, branch, published, prepared, url)


def execute(root, snapshot, cwd, tool, args, require_live):
    _require(tool in TOOLS and args.keys() == ({'head_sha'} if tool in (CANDIDATE, PUSH) else set()),
             'Unexpected GitHub delivery arguments.')
    try:
        policy = _policy(root)
    except WorkspaceError as exc:
        if tool == PREPARE:
            return {'ready': False, 'state': 'configuration_required', 'reason': str(exc)}
        raise
    issue = binding(snapshot)
    if not issue or issue.get('repository') != policy['repository']:
        raise WorkspaceError('Run must bind a Multica issue authorized for this repository.')
    upload_only = 'smoke_push' in policy
    _require(upload_only == (snapshot['definition']['id'] == UPLOAD_WORKFLOW),
             'Upload-only policy and Workflow must be selected together.')
    if upload_only:
        _require(tool in (PREPARE, CANDIDATE, PUSH), 'Upload-only smoke does not authorize PRs, review, merge or cleanup.')
    smoke = policy.get('smoke_push') if upload_only else policy.get('smoke_merge')
    if smoke:
        _require(all(issue[k] == smoke[k] for k in ('issue_id', 'workspace_id')),
                 'The smoke policy is reserved for one specific Multica issue and cannot run another issue.')
    scopes, command = multica_settings(root)
    _require('--server-url' in command and '--profile' in command,
             'Delivery requires both server_url and cli_profile for Multica.')
    connection = sha256(json.dumps(command, ensure_ascii=True).encode('ascii')).hexdigest()
    _require(issue['repository'] in {s['repository'] for s in _git_scopes(cwd, scopes)
             if s['workspace_id'] == issue['workspace_id'] and s['project_id'] == issue['project_id']},
             'The original issue and repository are outside the current delivery scope.')
    url = f'https://github.com/{policy["repository"]}.git'
    _origin(cwd, url)
    base_ref = _ref(cwd, policy['base_branch'])
    branch = 'evolis/runs/' + snapshot['run_id']
    ref = _ref(cwd, branch)
    if tool == PREPARE:
        def clean_head():
            _require(not _git(cwd, 'status', '--porcelain=v1', '--untracked-files=all', '--ignored', '--ignore-submodules=none')
                     and _git(cwd, 'rev-parse', '--abbrev-ref', 'HEAD') == 'HEAD',
                     'Prepare requires a clean detached Run worktree.')
            return _git(cwd, 'rev-parse', 'HEAD')

        current = clean_head()
        base = _remote(cwd, base_ref)
        _require(base is not None, 'Configured GitHub target branch does not exist.')
        _require(not smoke or base == smoke['base_sha'], 'Smoke target is no longer at its pinned seed.')
        _require(current in (snapshot['workspace']['base_sha'], base),
                 'Run HEAD no longer matches its seed or the approved remote base; preserved.')
        previous = [d['result']['base_sha'] for d in snapshot['decisions'] if d['kind'] == 'task_tool_finished'
                    and d.get('tool_name') == PREPARE and d.get('result', {}).get('ready') is True]
        _require(not previous or all(sha == base for sha in previous),
                 'GitHub target branch moved after preparation; stop and revalidate.')
        _git(cwd, 'fetch', '--no-tags', '--no-write-fetch-head', '--refmap=', 'origin', base)
        _require(_git(cwd, 'rev-parse', '--verify', base + '^{commit}') == base and _remote(cwd, base_ref) == base,
                 'Remote base changed during preparation.')
        require_live()
        _require(clean_head() == current, 'Run worktree changed during preparation; preserved.')
        if current != base:
            _git(cwd, 'switch', '--detach', base)
        return {'ready': True, 'base_sha': base, 'worktree': str(cwd), 'policy': policy, 'multica_connection': connection}
    prepared = _receipt(snapshot, PREPARE, accepted=True)
    _require(prepared['policy'] == policy and prepared['multica_connection'] == connection,
             'Delivery policy changed after preparation.')
    if tool in (CANDIDATE, PUSH):
        head = args['head_sha']
        _require(isinstance(head, str) and _OID.fullmatch(head) and _git(cwd, 'rev-parse', 'HEAD') == head
                 and head != prepared['base_sha'] and not _git(cwd, 'status', '--porcelain=v1', '--untracked-files=all'),
                 'Delivery requires a clean, committed candidate at the supplied full head.')
        _require(_remote(cwd, base_ref) == prepared['base_sha'], 'GitHub target branch moved; stop and revalidate.')
        _git(cwd, 'merge-base', '--is-ancestor', prepared['base_sha'], head)
        _require(_git(cwd, 'diff', '--name-only', prepared['base_sha'], head), 'The candidate has no changes.')
        if smoke:
            _smoke_candidate(cwd, smoke, head)
        if tool == CANDIDATE:
            return {'ready': True, 'head_sha': head}
        _require(_receipt(snapshot, CANDIDATE, accepted=True)['head_sha'] == head,
                 'The exact candidate must pass development Checkout before push.')
        observed = _remote(cwd, ref)
        _require(observed in (None, head), 'Run branch already contains a different candidate; no overwrite.')
        if observed is None:
            scope = {'repository': policy['repository'], 'ref': ref, 'head_sha': head, 'base_sha': prepared['base_sha']}
            require_live(reserve=True, push_scope=scope)
            _git(cwd, 'push', '--no-follow-tags', '--recurse-submodules=no', f'--force-with-lease={ref}:', 'origin', f'{head}:{ref}')
        _require(_remote(cwd, ref) == head, 'The pushed branch could not be independently read back.')
        return {'ready': True, 'branch': branch, 'head_sha': head, **({'upload_only': True} if upload_only else {})}
    if tool == DRAFT:
        pushed = _receipt(snapshot, PUSH)
        _require(_remote(cwd, ref) == pushed['head_sha'] and _remote(cwd, base_ref) == prepared['base_sha'],
                 'GitHub head or base changed before Draft creation.')
        return _find_pr(cwd, policy, branch, pushed['head_sha'], create=not _prior_write(snapshot, DRAFT),
                        issue=issue, run_id=snapshot['run_id'], require_live=require_live)
    if tool in (REQUEST, REVIEW):
        return _review(root, cwd, snapshot, policy, issue, branch, tool, require_live)
    review = _receipt(snapshot, REVIEW, accepted=True)
    published = _receipt(snapshot, DRAFT, accepted=True)
    _require(review['head_sha'] == published['head_sha'], 'Review does not cover the published candidate.')
    landed = _landing(cwd, policy, branch, published, prepared, url)
    if tool == LANDED:
        if not landed['ready'] and smoke:
            return _submit_smoke_merge(cwd, snapshot, policy, branch, published, prepared, url, require_live)
        if not landed['ready']:
            _require(_remote(cwd, base_ref) == prepared['base_sha'], 'Target branch moved after review; do not merge this candidate.')
        return landed
    _require(landed['ready'] and _receipt(snapshot, LANDED, accepted=True)['merge_sha'] == landed['merge_sha'],
             'A verified merge Checkout is required before cleanup.')
    worktree = Path(snapshot['workspace']['worktree'])
    if cwd != worktree:
        _require(cleanup_recovery_source(snapshot) == cwd, 'Original cleanup outcome is not verified.')
        return {'ready': True, 'removed_worktree': str(worktree), 'merge_sha': landed['merge_sha'], 'reconciled': True}
    _require(_git(cwd, 'rev-parse', 'HEAD') == published['head_sha']
             and not _git(cwd, 'status', '--porcelain=v1', '--untracked-files=all', '--ignored', '--ignore-submodules=none'),
             'The Run worktree contains other commits or local files; it was preserved.')
    require_live(reserve=True)
    _git(Path(snapshot['workspace']['repo_dir']), 'worktree', 'remove', '--', str(cwd))
    _require(not cwd.exists() and not cwd.is_symlink(), 'Worktree removal could not be verified.')
    return {'ready': True, 'removed_worktree': str(cwd), 'merge_sha': landed['merge_sha']}


@dataclass(frozen=True)
class DeliveryVerifier:
    tool: str

    def __call__(self, snapshot, task, claim, metadata, values):
        binding_id = snapshot['control']['binding']['binding_id']
        receipt = next((d for d in snapshot['decisions'] if d['kind'] == 'task_tool_finished' and d.get('call_id') == metadata.get('call_id')
               and d.get('task_name') == task and d.get('claim_id') == claim and d.get('binding_id') == binding_id
               and d.get('tool_name') == self.tool and d.get('status') == 'ok' and d.get('result', {}).get('ready') is True
               and not (d.get('late_after_stop') or d.get('late_after_takeover'))), None)
        if receipt is None:
            return ['A ready receipt from the expected tool, Run, and claim is required.']
        if self.tool == PUSH and receipt['result'].get('upload_only') is not True:
            return ['Only a scoped upload-only push receipt can complete this Task.']
        if self.tool == CANDIDATE:
            try:
                path = values['self_test']
                with path.open('rb') as stream:
                    raw = stream.read(65537)
                report = json.loads(raw) if len(raw) <= 65536 else None
                if (not isinstance(report, dict) or report.get('head_sha') != receipt['result']['head_sha']
                        or type(report.get('exit_code')) is not int or report['exit_code'] != 0
                        or not isinstance(report.get('command'), str) or not report['command'].strip()):
                    raise ValueError('test report mismatch')
            except (KeyError, AttributeError, OSError, ValueError, RecursionError):
                return ['A successful self-test report for the exact candidate SHA is required.']
        return []


DELIVERY_ACCEPTANCE = {**{f'evolis.github_{stage}_receipt': DeliveryVerifier(tool) for stage, tool in STAGES.items()},
                       'evolis.github_upload_receipt': DeliveryVerifier(PUSH)}
