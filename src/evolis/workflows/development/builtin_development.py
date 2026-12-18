"""Read-only gates for the bundled development flows; no publication authority."""

from ipaddress import ip_address
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from ...connectors.github import github_delivery as gh
from ...connectors.multica.multica_integration import valid_role_name
from ...connectors.multica.multica_intake import _repo, _uuid, binding
from ...connectors.git.workspace import WorkspaceError, _git

GENERIC = 'generic-pr-development'
EVOLIS = 'evolis-development'
REVIEW = 'evolis_development_review'
LANDING = 'evolis_development_landing'
ROLE = 'evolis_multica_role'
STAGES = {REVIEW: 'review', LANDING: 'landing'}
_PLATFORMS = ('windows', 'macos', 'linux')
_DNS_LABEL = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', re.ASCII)
_DNS_SUFFIX = re.compile(r'(?:[a-z]{2,63}|xn--[a-z0-9-]{1,59})', re.ASCII)
_LOCAL_SUFFIXES = {'localhost', 'local', 'internal', 'lan', 'home', 'onion', 'invalid', 'test', 'example'}


def _read(path):
    try:
        with path.open('rb') as stream:
            data = stream.read(65537)
        value = json.loads(data) if len(data) <= 65536 else None
        if isinstance(value, dict):
            return value
    except (OSError, ValueError, RecursionError):
        pass
    raise WorkspaceError('Missing or invalid development configuration or evidence file.')


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def legacy_roles(root, workspace):
    config = _read(root / 'evolis' / 'multica-roles.json')
    expected, roles = config.get('multica_workspace_id'), config.get('roles')
    gh._require(config.keys() == {'multica_workspace_id', 'roles'} and _uuid(expected)
                and isinstance(roles, dict) and bool(roles) and all(
                    valid_role_name(name) and isinstance(row, dict)
                    and {'agent_id'} <= row.keys() <= {'agent_id', 'platform'} and _uuid(row['agent_id'])
                    and ('platform' not in row or row['platform'] in _PLATFORMS)
                    for name, row in roles.items()), 'Invalid Multica role configuration.')
    if workspace != expected:
        raise WorkspaceError('Role workspace must match the verified Run issue binding.')
    return roles


def configured_roles(root, snapshot):
    """Resolve roles from the Run’s frozen route, with legacy compatibility."""
    bound = binding(snapshot)
    if not bound:
        raise WorkspaceError('Role workspace must match the verified Run issue binding.')
    from ...core.config.workflow_config import frozen
    if (scope := snapshot.get('execution_scope') or {}).get('issue') or (scope and not frozen(snapshot)):
        original = scope.get('issue') or {}
        gh._require(all(bound.get(k) == original.get(k) for k in ('connection', 'workspace_id', 'issue_id')),
                    'Role workspace must match the verified Run issue binding.')
        roles = frozen(snapshot).get('roles', original.get('roles') or {})
    else:
        roles = frozen(snapshot).get('roles') or legacy_roles(root, bound['workspace_id'])
    return bound, roles


def resolve_role(root, snapshot, _cwd, args):
    role = args.get('role')
    gh._require(args.keys() == {'role'} and valid_role_name(role), 'Expected one configured Multica role name.')
    bound, roles = configured_roles(root, snapshot)
    gh._require(role in roles, 'Role was not configured for this Run’s workspace at creation.')
    return {'workspace_id': bound['workspace_id'], 'issue_id': bound['issue_id'], 'role': role, **roles[role]}


def _policy(root, workflow):
    config = _read(root / 'evolis' / f'{workflow}.json')
    repo, reviewer = config.get('repository', ''), config.get('reviewer', '')
    required = {'repository', 'reviewer'}
    base = 'main'
    if workflow == EVOLIS:
        required.add('release_branch')
        base = config.get('release_branch')
        gh._require(_matches(re.compile(r'release-\d{14}-[0-9a-f]{3}'), base),
                    'Expected a dedicated Evolis release branch.')
    gh._require(config.keys() == required and _repo(repo)
                and _matches(re.compile(r'[A-Za-z0-9][A-Za-z0-9-]{0,38}'), reviewer), 'Invalid development PR policy.')
    gh._require((repo.lower() == 'huazurestar/hermes-evolis') == (workflow == EVOLIS),
                'Use the Evolis-specific workflow only for the Evolis repository.')
    return {'repository': repo, 'reviewer': reviewer.lower(), 'base_branch': base}


def _checkout_metadata(snapshot, task):
    gh._require(snapshot['task_states'].get(task) == 'S', f'Checkout must first complete {task}.')
    for row in reversed(snapshot['decisions']):
        if (row.get('kind') == 'checkout' and row.get('task_name') == task
                and row.get('action') == 'success' and row.get('to') == 'S'):
            return row.get('metadata', {})
    raise WorkspaceError(f'No accepted Checkout for {task}.')


def _approved(cwd, path, login, head, author):
    gh._require(isinstance(author, str) and login != author.lower(), 'The PR author cannot be its reviewer.')
    # Paginate and consider the latest decisive review, not later comments.
    pages = gh._cli(['gh', 'api', '--hostname', 'github.com', '--method', 'GET', '--paginate', '--slurp',
                     path + '/reviews?per_page=100'], 'GitHub review read', cwd)
    gh._require(isinstance(pages, list) and all(isinstance(page, list) for page in pages), 'Invalid GitHub reviews.')
    latest = None
    for page in pages:
        for row in page:
            gh._require(isinstance(row, dict), 'Invalid GitHub review row.')
            user = (row.get('user') or {}).get('login')
            if (isinstance(user, str) and user.lower() == login
                    and row.get('state') in ('APPROVED', 'CHANGES_REQUESTED', 'DISMISSED')):
                latest = row
    if (not latest or latest.get('state') != 'APPROVED' or latest.get('commit_id') != head
            or type(latest.get('id')) is not int or latest['id'] <= 0):
        raise WorkspaceError('The designated reviewer has not approved the exact current head.')
    return latest['id']


def execute(root, snapshot, cwd, tool, args):
    workflow = snapshot['definition']['id']
    gh._require(workflow in (GENERIC, EVOLIS), 'This PR gate is scoped to bundled development workflows.')
    policy = _policy(root, workflow)
    branch_info = _checkout_metadata(snapshot, 'prepare')
    branch, base = branch_info.get('branch'), branch_info.get('baseline')
    head = _checkout_metadata(snapshot, 'develop').get('head_sha')
    gh._require(_matches(re.compile(r'work-[A-Za-z0-9][A-Za-z0-9._-]{0,100}'), branch)
                and _matches(gh._OID, base) and _matches(gh._OID, head) and head != base,
                'Expected a distinct committed candidate on an isolated work- branch.')
    url = f'https://github.com/{policy["repository"]}.git'
    gh._origin(cwd, url)
    target_ref = gh._ref(cwd, policy['base_branch'])
    head_ref = gh._ref(cwd, branch)
    if tool == REVIEW:
        number = args.get('pr_number')
        gh._require(args.keys() == {'pr_number'} and type(number) is int and number > 0, 'Expected one PR number.')
        _checkout_metadata(snapshot, 'verify')
        gh._require(_git(cwd, 'rev-parse', 'HEAD') == head
                    and _git(cwd, 'symbolic-ref', 'HEAD') == head_ref,
                    'The Run worktree no longer matches the candidate.')
        _git(cwd, 'merge-base', '--is-ancestor', base, head)
        gh._require(gh._remote(cwd, target_ref) == base and gh._remote(cwd, head_ref) == head,
                    'The remote head or base differs from the verified candidate.')
    else:
        gh._require(tool == LANDING and not args, 'Landing does not accept a new PR number.')
        accepted = gh._receipt(snapshot, REVIEW, accepted=True)
        number = accepted['pr_number']
        gh._require(all(accepted[k] == v for k, v in (
            ('policy', policy), ('branch', branch), ('base_sha', base), ('head_sha', head))),
            'PR identity or policy changed after review.')
    path = f'repos/{policy["repository"]}/pulls/{number}'
    pr = gh._gh(cwd, path)
    gh._require(gh._pr(pr, policy, branch, head) == number, 'PR number does not match.')
    author = (pr.get('user') or {}).get('login')
    review = _approved(cwd, path, policy['reviewer'], head, author)
    receipt = {'ready': True, 'pr_number': number, 'pr_url': f'https://github.com/{policy["repository"]}/pull/{number}',
               'head_sha': head, 'base_sha': base, 'branch': branch, 'policy': policy, 'review_id': review}
    if tool == REVIEW:
        gh._require(pr.get('state') == 'open' and pr.get('merged') is False and pr.get('draft') is False
                    and gh._remote(cwd, target_ref) == base and gh._remote(cwd, head_ref) == head,
                    'Expected an open reviewable PR with unchanged refs.')
        return receipt
    merged = pr.get('merge_commit_sha')
    gh._require(pr.get('state') == 'closed' and pr.get('merged') is True and _matches(gh._OID, merged),
                'Waiting for an authorized operator to merge the reviewed PR.')
    with TemporaryDirectory(prefix='evolis-development-landing-') as temp:
        _git(temp, 'init', '--bare', '--quiet', '--object-format=sha1')
        _git(temp, 'remote', 'add', 'origin', url)
        gh._origin(temp, url)
        _git(temp, 'fetch', '--no-tags', 'origin', target_ref)
        tip = _git(temp, 'rev-parse', '--verify', 'FETCH_HEAD^{commit}')
        _git(temp, 'merge-base', '--is-ancestor', merged, tip)
        parents = _git(temp, 'rev-list', '--parents', '-n', '1', merged).split()
        allowed = [[merged, base]] if workflow == EVOLIS else [[merged, base], [merged, base, head]]
        gh._require(parents in allowed and _git(temp, 'rev-parse', merged + '^{tree}')
                    == _git(cwd, 'rev-parse', head + '^{tree}'),
                    'Landing parents or file tree differ from the reviewed candidate.')
    return {**receipt, 'merge_sha': merged, 'target_sha': tip}


def verify_self_test(snapshot, report):
    try:
        head = _checkout_metadata(snapshot, 'develop').get('head_sha')
        if _matches(gh._OID, head) and report.get('head_sha') == head:
            return []
    except WorkspaceError:
        pass
    return ['Self-test must report the exact frozen candidate head_sha.']


def _preview_config_present(snapshot, report_path):
    # Checkout has already resolved the file inside <profile>/evolis/evidence/<run_id>.
    # Use the outermost match so nested evidence directories cannot shadow Profile policy.
    for parent in reversed(report_path.parents):
        if (parent.name == snapshot.get('run_id') and parent.parent.name == 'evidence'
                and parent.parent.parent.name == 'evolis'):
            try:
                (parent.parents[1] / 'preview.json').lstat()
            except FileNotFoundError:
                return False
            except OSError:
                raise WorkspaceError('Could not determine remote preview policy.') from None
            return True
    return False


def _public_preview_url(value):
    if (not isinstance(value, str) or not value or '\\' in value
            or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)
            or re.search(r'%(?![0-9A-Fa-f]{2})', value)):
        return False
    try:
        parsed = urlsplit(value)
        host, port = parsed.hostname, parsed.port
    except ValueError:
        return False
    if (parsed.scheme not in ('https', 'http') or not host or port == 0
            or not re.fullmatch(r'(?:\[[0-9a-fA-F:.]+\]|[A-Za-z0-9.-]+)(?::[0-9]+)?', parsed.netloc)):
        return False
    host = host.removesuffix('.')
    try:
        address = ip_address(host)
    except ValueError:
        labels = host.split('.')
        return (len(host) <= 253 and len(labels) >= 2 and labels[-1] not in _LOCAL_SUFFIXES
                and _DNS_SUFFIX.fullmatch(labels[-1]) is not None
                and all(_DNS_LABEL.fullmatch(label) for label in labels))
    return address.is_global and not address.is_multicast and not address.is_reserved


def _preview_receipt(receipt, expected_status):
    return (isinstance(receipt, dict) and receipt.get('status') == expected_status
            and isinstance(receipt.get('evidence'), str) and bool(receipt['evidence'].strip()))


def _verify_preview(report):
    env = report['environment']
    if (env.get('production_profile') is not False
            or env['profile'].strip().casefold() in {'default', 'prod', 'production'}):
        return ['Remote preview must use an isolated non-production Profile (production_profile: false).']
    preview = report.get('remote_preview')
    if not isinstance(preview, dict) or not _public_preview_url(url := env.get('public_url')):
        return ['Remote preview requires a bare, full public HTTP(S) public_url.']
    summary = preview.get('handoff_summary')
    if not isinstance(summary, str) or url not in summary.splitlines():
        return ['Handoff summary must contain the exact public_url on a line by itself.']
    reach = preview.get('external_reachability')
    if (not isinstance(reach, dict) or not _preview_receipt(reach, 'pass') or reach.get('url') != url
            or type(reach.get('http_status')) is not int or not 200 <= reach['http_status'] < 300
            or not isinstance(reach.get('checked_from'), str) or not reach['checked_from'].strip()):
        return ['Record a passing external reachability receipt from a separate client for the exact public_url.']
    cleanup = preview.get('cleanup')
    if not (_preview_receipt(cleanup, 'completed') or _preview_receipt(cleanup, 'scheduled')):
        return ['Record the scoped preview cleanup receipt or scheduled cleanup instructions.']
    return []


def verify_targeted_test(snapshot, _task, _claim, metadata, values):
    try:
        head = _checkout_metadata(snapshot, 'develop').get('head_sha')
        report = _read(values['targeted_test'])
        cases = report.get('cases')
        env = report.get('environment')
        if not (
            _matches(gh._OID, head) and report.get('head_sha') == head
            and isinstance(env, dict) and env.get('platform') in _PLATFORMS
            and all(isinstance(env.get(k), str) and env[k].strip()
                    for k in ('host', 'profile', 'reachability_evidence'))
            and env.get('isolated_profile') is True and env.get('independent_port') is True
            and type(env.get('port')) is int and 0 < env['port'] < 65536
            and isinstance(cases, list) and cases and all(
                isinstance(row, dict) and row.get('kind') in ('workflow', 'ui', 'cli', 'other')
                and row.get('verdict') == 'pass' and all(isinstance(row.get(k), str) and row[k].strip()
                                                 for k in ('scenario', 'evidence')) for row in cases)
        ):
            return [
                'Target-host evidence must describe passing scenarios for the exact candidate and isolated environment.'
            ]
        flags = [source['require_remote_preview'] for source in (report, metadata)
                 if 'require_remote_preview' in source]
        if any(type(flag) is not bool for flag in flags):
            return ['require_remote_preview must be a JSON boolean.']
        from ...core.config.workflow_config import frozen
        policy = frozen(snapshot)
        if (any(flags) or policy.get('require_remote_preview') is True
                or _preview_config_present(snapshot, values['targeted_test'])):
            return _verify_preview(report)
        return []
    except (WorkspaceError, KeyError, AttributeError):
        return ['Missing or invalid targeted test report.']


ACCEPTANCE = {'evolis.builtin_development_review': gh.DeliveryVerifier(REVIEW),
              'evolis.builtin_development_landing': gh.DeliveryVerifier(LANDING),
              'evolis.targeted_test': verify_targeted_test}
