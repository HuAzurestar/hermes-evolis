"""A fixed-scope experiment against the designated public GitHub fixture."""

from dataclasses import dataclass
from hashlib import new as new_hash
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from .workspace import WorkspaceError, _git, bound_worktree, git_status

WEB_REPO = 'https://github.com/HuAzurestar/test-repo'
REPO = WEB_REPO + '.git'
PUBLISH = 'evolis_experiment_publish'
READ = 'evolis_experiment_read'


def _spec(run_id):
    if not re.fullmatch('[0-9a-f]{32}', run_id):
        raise WorkspaceError('Invalid experiment Run ID.')
    return f'evolis/pola-20/{run_id}', f'evolis-pola-20-{run_id}.txt', f'POLA-20 {run_id}'


def _ref(branch):
    return f'refs/heads/{branch}'


def _object_format(oid):
    if isinstance(oid, str) and re.fullmatch('[0-9a-f]{40}', oid):
        return 'sha1'
    if isinstance(oid, str) and re.fullmatch('[0-9a-f]{64}', oid):
        return 'sha256'
    raise WorkspaceError('Expected a full Git object ID for the experiment.')


def _expected_file(sha, path, content, cwd, object_format):
    # Compare raw blob hashes so text-mode output cannot hide CRLF or
    # whitespace differences. Reject executable files and symlinks too.
    blob = (content + '\n').encode('ascii')
    expect = new_hash(object_format, f'blob {len(blob)}\0'.encode('ascii') + blob).hexdigest()
    return _git(cwd, 'ls-tree', sha, '--', path) == f'100644 blob {expect}\t{path}'


def _read(run_id, base):
    branch, path, content = _spec(run_id)
    ref = _ref(branch)
    object_format = _object_format(base)
    # Fresh object database: never read the A worktree, index, cached refs, or
    # shared objects. Fetching here does not write to GitHub or the Run repo.
    with TemporaryDirectory(prefix='evolis-remote-') as directory:
        _git(directory, 'init', '--bare', '--quiet', f'--object-format={object_format}')
        _git(directory, 'fetch', '--no-tags', '--depth=2', REPO, ref)
        sha = _git(directory, 'rev-parse', '--verify', 'FETCH_HEAD^{commit}')
        if _git(directory, 'ls-remote', '--exit-code', '--refs', REPO, ref) != f'{sha}\t{ref}':
            raise WorkspaceError('Remote branch changed during verification.')
        if (_git(directory, 'rev-list', '--parents', '-n', '1', sha) != f'{sha} {base}'
                or _git(directory, 'diff-tree', '--no-commit-id', '--no-renames', '--name-status', '-r', sha)
                != f'A\t{path}'
                or not _expected_file(sha, path, content, directory, object_format)):
            raise WorkspaceError('Remote commit does not match the pinned base and exact experiment file.')
    url = f'{WEB_REPO}/blob/{sha}/{path}'
    return {'branch': branch, 'head_sha': sha, 'path': path, 'content': content + '\n', 'url': url}


def is_experiment_tool(name):
    return name in (PUBLISH, READ)


class PublishFailure(WorkspaceError):
    """An unsuccessful publish with safe facts for independent reconciliation."""

    def __init__(self, message, *, phase, branch, path, base_sha, local_sha=None):
        super().__init__(message)
        self.facts = {'phase': phase, 'branch': branch, 'path': path, 'base_sha': base_sha, 'local_sha': local_sha,
                      'remote_write': {'push': 'unknown', 'verify': 'confirmed'}.get(phase, 'not_attempted')}


def execute(name, snapshot, cwd, args):
    if args:
        raise WorkspaceError('Experiment tools accept only an optional cwd.')
    run_id = snapshot['run_id']
    base = snapshot['workspace']['base_sha']
    branch, path, content = _spec(run_id)
    if name == READ:
        return _read(run_id, base)
    ref = _ref(branch)
    phase, pinned, sha = 'preflight', None, None

    def failure(message):
        return PublishFailure(message, phase=phase, branch=branch, path=path, base_sha=pinned, local_sha=sha)

    try:
        object_format = _object_format(base)
        pinned = base
        if (_git(cwd, 'remote', 'get-url', 'origin') != REPO
                or _git(cwd, 'remote', 'get-url', '--push', 'origin') != REPO):
            raise failure('Publish requires the designated HTTPS test-repo origin.')
        if _git(cwd, 'ls-remote', '--exit-code', REPO, 'HEAD') != f'{base}\tHEAD':
            raise failure('Pinned base must match the published test-repo HEAD; no local history will be pushed.')
        if _git(cwd, 'rev-parse', 'HEAD') != base or git_status(cwd, {})['status']:
            raise failure('Publish requires the clean, pinned Run worktree.')

        phase = 'prepare'
        with (Path(cwd) / path).open('xb') as stream:
            stream.write((content + '\n').encode('ascii'))
        _git(cwd, '-c', 'core.autocrlf=false', 'add', '--', path)
        _git(cwd, 'commit', '--only', '-m', f'POLA-20 experiment {run_id}', '--', path)
        candidate = _git(cwd, 'rev-parse', '--verify', 'HEAD^{commit}')
        if _object_format(candidate) != object_format:
            raise failure('Local commit object format differs from the pinned base.')
        sha = candidate
        if (not _expected_file(sha, path, content, cwd, object_format)
                or _git(cwd, 'rev-list', '--parents', '-n', '1', sha) != f'{sha} {base}'
                or _git(cwd, 'diff-tree', '--no-commit-id', '--no-renames', '--name-status', '-r', sha) != f'A\t{path}'):
            raise failure('Local commit is not a single new experiment file on the pinned base.')

        phase = 'push'
        # The empty lease requires a nonexistent destination. Never update an
        # existing branch or retry a push whose response might have been lost.
        refspec = f'{sha}:{ref}'
        pushed = _git(cwd, 'push', '--porcelain', '--no-follow-tags', '--recurse-submodules=no',
                      f'--force-with-lease={ref}:', REPO, refspec)
        # Git can exit successfully without writing if the destination already
        # points at the same SHA. Only a new-ref status confirms this write.
        if not any(line.startswith(f'*\t{refspec}\t') for line in pushed.splitlines()):
            raise failure('Git push did not confirm creation of the experiment branch.')

        phase = 'verify'
        observed = _read(run_id, base)
        if observed['head_sha'] != sha:
            raise failure('Remote branch does not point to the commit that was pushed.')
    except PublishFailure:
        raise
    except Exception as exc:
        # Git/OS exceptions can contain paths or credentials. Only record our
        # own stable messages and validated experiment identifiers.
        raise failure({
            'preflight': 'Publish preflight failed; no push was attempted.',
            'prepare': 'Local experiment commit preparation failed; no push was attempted.',
            'push': 'Git push failed; the remote write outcome is unknown.',
            'verify': 'Push succeeded, but independent remote verification failed.',
        }[phase]) from exc
    return {**observed, 'worktree': str(cwd)}


@dataclass(frozen=True)
class ExperimentVerifier:
    tool: str

    def __call__(self, snapshot, task_name, claim_id, metadata, evidence):
        # Only an outcome persisted by this task and claim can qualify. An
        # unsuccessful or uncertain push cannot be replaced by model prose.
        decision = next((entry for entry in reversed(snapshot['decisions'])
                         if entry.get('kind') == 'task_tool_finished' and not entry.get('late_after_stop')
                         and entry.get('task_name') == task_name and entry.get('claim_id') == claim_id
                         and entry.get('tool_name') == self.tool), None)
        if decision is None or decision['status'] != 'ok':
            return ['no successful experiment tool receipt for the current claim']
        result = decision['experiment_result']
        keys = ('branch', 'head_sha', 'worktree') if self.tool == PUBLISH else ('branch', 'head_sha', 'content')
        if any(metadata.get(key) != result[key] for key in keys) or evidence.get('remote_file') != result['url']:
            return ['metadata or remote_file does not match the recorded tool result']
        try:
            if self.tool == PUBLISH:
                bound_worktree(snapshot['workspace'], result['worktree'])
            live = _read(snapshot['run_id'], snapshot['workspace']['base_sha'])
        except WorkspaceError as exc:
            return [str(exc)]
        if any(result[key] != value for key, value in live.items()):
            return ['remote branch, commit or exact file content changed']
        if self.tool == READ:
            a = next((entry for entry in reversed(snapshot['decisions'])
                      if entry.get('kind') == 'checkout' and entry.get('task_name') == 'A'
                      and entry.get('action') == 'success' and entry.get('to') == 'S'), None)
            if a is None or any(a['metadata'].get(key) != live[key] for key in ('branch', 'head_sha')):
                return ['remote result does not match Task A’s accepted branch and SHA']
        return []


EXPERIMENT_ACCEPTANCE = {
    'evolis.experiment_published': ExperimentVerifier(PUBLISH),
    'evolis.experiment_read': ExperimentVerifier(READ),
}
