"""One reviewed GitHub candidate per Run, with Multica handoff and safe cleanup."""

from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import urlencode

from .multica_intake import _git_scopes, _repo, _settings as multica_settings, _uuid, binding
from .workspace import WorkspaceError, _git

PREPARE = 'evolis_github_prepare'
CANDIDATE = 'evolis_github_candidate'
PUSH = 'evolis_github_push'
DRAFT = 'evolis_github_draft'
REQUEST = 'evolis_multica_review_request'
REVIEW = 'evolis_multica_review_read'
LANDED = 'evolis_github_verify_merge'
CLEANUP = 'evolis_github_cleanup'
STAGES = {'prepare': PREPARE, 'develop': CANDIDATE, 'publish': DRAFT, 'review': REVIEW, 'merge': LANDED, 'cleanup': CLEANUP}
TOOLS = frozenset((*STAGES.values(), PUSH, REQUEST))
_OID = re.compile('[0-9a-f]{40}')  # GitHub's supported repository object format.
_BRANCH = re.compile('[A-Za-z0-9][A-Za-z0-9_./-]{0,179}')


def _require(ok, message):
    if not ok:
        raise WorkspaceError(message)


def _policy(root):
    try:
        config = json.loads((root / 'evolis/github-delivery.json').read_text(encoding='utf-8-sig'))
    except (OSError, ValueError) as exc:
        raise WorkspaceError('Missing or invalid Profile evolis/github-delivery.json.') from exc
    _require(isinstance(config, dict) and config.keys() == {'repository', 'base_branch', 'reviewer_id'}
             and _repo(config['repository']) and _uuid(config['reviewer_id'])
             and isinstance(config['base_branch'], str) and _BRANCH.fullmatch(config['base_branch'])
             and not config['base_branch'].startswith('evolis/runs/'), 'Invalid GitHub delivery policy.')
    return config


def _receipt(snapshot, tool, *, accepted=False):
    selected = {d['metadata'].get('call_id') for d in snapshot['decisions']
                if d['kind'] == 'checkout' and d.get('to') == 'S'} if accepted else None
    for d in reversed(snapshot['decisions']):
        if (d['kind'] == 'task_tool_finished' and d.get('tool_name') == tool and d.get('status') == 'ok'
                and not (d.get('late_after_stop') or d.get('late_after_takeover'))
                and d['result'].get('ready') is True and (selected is None or d['call_id'] in selected)):
            return d['result']
    raise WorkspaceError('The required earlier delivery receipt is missing.')


def _prior_write(snapshot, tool):
    return any(d['kind'] == 'delivery_write_intent' and d.get('tool_name') == tool for d in snapshot['decisions'])


def _cli(cmd, label, cwd, data=None):
    env = {**os.environ, 'GH_PROMPT_DISABLED': '1', 'GH_NO_UPDATE_NOTIFIER': '1'}
    try:
        result = subprocess.run(cmd, cwd=cwd, env=env, input=data, capture_output=True,
                                check=True, timeout=30, encoding='utf-8-sig')
        return json.loads(result.stdout)
    except (OSError, UnicodeError, ValueError, subprocess.SubprocessError) as exc:
        raise WorkspaceError(f'{label} failed or did not return JSON. Do not repeat an unknown remote write.') from exc


def _gh(cwd, path, *, body=None):
    return _cli(['gh', 'api', '--hostname', 'github.com', '--method', 'GET' if body is None else 'POST', path,
                 *([] if body is None else ['--input', '-'])], 'GitHub API', cwd,
                data=None if body is None else json.dumps(body, ensure_ascii=True))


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
    scopes, command = multica_settings(root)
    _require('--server-url' in command and any(s['workspace_id'] == issue['workspace_id']
             and s['project_id'] == issue['project_id'] for s in _git_scopes(cwd, scopes)),
             'The original Multica issue is outside the current delivery scope.')
    return [*command, '--workspace-id', issue['workspace_id'], 'issue', 'comment']


def _comments(command, cwd, issue, *filters):
    rows = _cli([*command, 'list', issue['issue_id'], *filters, '--output', 'json'], 'Multica comment read', cwd)
    _require(isinstance(rows, list) and all(isinstance(r, dict) for r in rows), 'Unexpected Multica comments response.')
    return [r for r in rows if r.get('issue_id') == issue['issue_id'] and _uuid(r.get('id'))]


def _review(root, cwd, snapshot, policy, issue, branch, tool, require_live):
    published = _receipt(snapshot, DRAFT, accepted=True)
    number, head = published['pr_number'], published['head_sha']
    live = _gh(cwd, f'repos/{policy["repository"]}/pulls/{number}')
    _require(_pr(live, policy, branch, head) == number and live.get('state') == 'open',
             'Only the exact open PR can be reviewed.')
    reviewer = policy['reviewer_id']
    marker = f'Evolis-Run: {snapshot["run_id"]}'
    request = (f'[@Reviewer](mention://agent/{reviewer})\n{marker}\n'
               f'{published["pr_url"]}\n{head}\n'
               'Please independently review only this exact head. Do not modify the PR or issue. '
               f'Reply directly with `PASS {head}` on its own line and a separate `Evidence: <verification>` line.')
    command = _multica(root, cwd, issue)
    if tool == REQUEST:
        rows = _comments(command, cwd, issue, '--roots-only', '--full')
        matches = [r['id'] for r in rows if r.get('parent_id') is None and r.get('content') == request]
        _require(len(matches) <= 1, 'More than one matching review request; no repost.')
        if not matches:
            _require(not _prior_write(snapshot, REQUEST), 'Earlier review request is unconfirmed; reconcile the original thread. No repost.')
            require_live(reserve=True)
            reply = _cli([*command, 'add', issue['issue_id'], '--content-stdin', '--output', 'json'],
                         'Multica review request', cwd, data=request)
            _require(isinstance(reply, dict) and _uuid(reply.get('id')), 'Review request returned no verified comment ID.')
            matches = [reply['id']]
        trigger = matches[0]
    else:
        trigger = _receipt(snapshot, REQUEST)['trigger_comment_id']
    rows = _comments(command, cwd, issue, '--thread', trigger, '--full')
    _require(len([r for r in rows if r['id'] == trigger and r.get('content') == request]) == 1,
             'The original review request could not be read back.')
    if tool == REQUEST:
        return {'ready': True, 'trigger_comment_id': trigger, 'head_sha': head}
    replies = [r for r in rows if r.get('parent_id') == trigger and r.get('author_type') == 'agent'
               and r.get('author_id') == reviewer and _uuid(r.get('source_task_id'))]
    verdict = f'PASS {head}'
    if len(replies) != 1 or not isinstance(content := replies[0].get('content'), str):
        return {'ready': False, 'state': 'waiting_or_ambiguous', 'trigger_comment_id': trigger}
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    if (lines.count(verdict) != 1 or not any(line.startswith('Evidence:') and line[9:].strip() for line in lines)
            or any(line.startswith(('FAIL', 'BLOCKED')) for line in lines)):
        return {'ready': False, 'state': 'not_approved', 'trigger_comment_id': trigger}
    candidate = replies[0]['source_task_id']
    runs = _cli([*command[:-1], 'runs', issue['issue_id'], '--output', 'json'], 'Multica reviewer Run read', cwd)
    _require(isinstance(runs, list) and all(isinstance(r, dict) for r in runs), 'Unexpected Multica runs response.')
    matches = [r for r in runs if r.get('trigger_comment_id') == trigger and r.get('agent_id') == reviewer
               and r.get('issue_id') == issue['issue_id'] and r.get('workspace_id') == issue['workspace_id']]
    if len(matches) != 1 or (matches[0].get('id'), matches[0].get('status')) != (candidate, 'completed'):
        return {'ready': False, 'state': 'review_run_unconfirmed', 'trigger_comment_id': trigger}
    return {'ready': True, 'trigger_comment_id': trigger, 'reply_comment_id': replies[0]['id'],
            'review_run_id': candidate, 'head_sha': head, 'reviewer_id': reviewer}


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


def execute(root, snapshot, cwd, tool, args, require_live):
    _require(tool in TOOLS and args.keys() == ({'head_sha'} if tool in (CANDIDATE, PUSH) else set()),
             'Unexpected GitHub delivery arguments.')
    policy = _policy(root)
    issue = binding(snapshot)
    if not issue or issue.get('repository') != policy['repository']:
        raise WorkspaceError('Run must bind a Multica issue authorized for this repository.')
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
        _require(not _git(cwd, 'status', '--porcelain=v1', '--untracked-files=all', '--ignored')
                 and _git(cwd, 'rev-parse', 'HEAD') == snapshot['workspace']['base_sha'],
                 'Prepare requires the clean, untouched Run worktree.')
        _git(cwd, 'fetch', '--no-tags', 'origin', base_ref)
        base = _git(cwd, 'rev-parse', '--verify', 'FETCH_HEAD^{commit}')
        _require(_OID.fullmatch(base) and _remote(cwd, base_ref) == base, 'Remote base changed during preparation.')
        require_live()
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
        if tool == CANDIDATE:
            return {'ready': True, 'head_sha': head}
        _require(_receipt(snapshot, CANDIDATE, accepted=True)['head_sha'] == head,
                 'The exact candidate must pass development Checkout before push.')
        observed = _remote(cwd, ref)
        _require(observed in (None, head), 'Run branch already contains a different candidate; no overwrite.')
        if observed is None:
            _require(not _prior_write(snapshot, PUSH), 'Earlier push is unconfirmed; reconcile the original remote branch. No repost.')
            require_live(reserve=True)
            _git(cwd, 'push', '--no-follow-tags', '--recurse-submodules=no', f'--force-with-lease={ref}:', 'origin', f'{head}:{ref}')
        _require(_remote(cwd, ref) == head, 'The pushed branch could not be independently read back.')
        return {'ready': True, 'branch': branch, 'head_sha': head}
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
        if not landed['ready']:
            _require(_remote(cwd, base_ref) == prepared['base_sha'], 'Target branch moved after review; do not merge this candidate.')
        return landed
    _require(landed['ready'] and _receipt(snapshot, LANDED, accepted=True)['merge_sha'] == landed['merge_sha'],
             'A verified merge Checkout is required before cleanup.')
    _require(_git(cwd, 'rev-parse', 'HEAD') == published['head_sha']
             and not _git(cwd, 'status', '--porcelain=v1', '--untracked-files=all', '--ignored', '--ignore-submodules=none'),
             'The Run worktree contains other commits or local files; it was preserved.')
    require_live()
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


DELIVERY_ACCEPTANCE = {f'evolis.github_{stage}_receipt': DeliveryVerifier(tool) for stage, tool in STAGES.items()}
