"""A fixed-scope experiment against the designated public GitHub fixture."""

from dataclasses import dataclass
from hashlib import sha1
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


def _expected_file(sha, path, content, cwd):
    # Compare raw blob hashes so text-mode output cannot hide CRLF or
    # whitespace differences. Reject executable files and symlinks too.
    blob = (content + '\n').encode('ascii')
    expect = sha1(f'blob {len(blob)}\0'.encode('ascii') + blob).hexdigest()
    return _git(cwd, 'ls-tree', sha, '--', path) == f'100644 blob {expect}\t{path}'


def _read(run_id, base):
    branch, path, content = _spec(run_id)
    ref = _ref(branch)
    # Fresh object database: never read the A worktree, index, cached refs, or
    # shared objects. Fetching here does not write to GitHub or the Run repo.
    with TemporaryDirectory(prefix='evolis-remote-') as directory:
        _git(directory, 'init', '--bare', '--quiet')
        _git(directory, 'fetch', '--no-tags', '--depth=2', REPO, ref)
        sha = _git(directory, 'rev-parse', '--verify', 'FETCH_HEAD^{commit}')
        if _git(directory, 'ls-remote', '--exit-code', '--refs', REPO, ref) != f'{sha}\t{ref}':
            raise WorkspaceError('Remote branch changed during verification.')
        if (_git(directory, 'rev-list', '--parents', '-n', '1', sha) != f'{sha} {base}'
                or _git(directory, 'diff-tree', '--no-commit-id', '--no-renames', '--name-status', '-r', sha)
                != f'A\t{path}'
                or not _expected_file(sha, path, content, directory)):
            raise WorkspaceError('Remote commit does not match the pinned base and exact experiment file.')
    url = f'{WEB_REPO}/blob/{sha}/{path}'
    return {'branch': branch, 'head_sha': sha, 'path': path, 'content': content + '\n', 'url': url}


def is_experiment_tool(name):
    return name in (PUBLISH, READ)


def execute(name, snapshot, cwd, args):
    if args:
        raise WorkspaceError('Experiment tools accept only an optional cwd.')
    run_id = snapshot['run_id']
    base = snapshot['workspace']['base_sha']
    branch, path, content = _spec(run_id)
    if name == READ:
        return _read(run_id, base)
    if (_git(cwd, 'remote', 'get-url', 'origin') != REPO
            or _git(cwd, 'remote', 'get-url', '--push', 'origin') != REPO):
        raise WorkspaceError('Publish requires the designated HTTPS test-repo origin.')
    if _git(cwd, 'ls-remote', '--exit-code', REPO, 'HEAD') != f'{base}\tHEAD':
        raise WorkspaceError('Pinned base must match the published test-repo HEAD; no local history will be pushed.')
    if _git(cwd, 'rev-parse', 'HEAD') != base or git_status(cwd, {})['status']:
        raise WorkspaceError('Publish requires the clean, pinned Run worktree.')
    with (Path(cwd) / path).open('xb') as stream:
        stream.write((content + '\n').encode('ascii'))
    _git(cwd, '-c', 'core.autocrlf=false', 'add', '--', path)
    _git(cwd, 'commit', '--only', '-m', f'POLA-20 experiment {run_id}', '--', path)
    sha = _git(cwd, 'rev-parse', 'HEAD')
    ref = _ref(branch)
    # The empty lease requires a nonexistent destination. No update to an
    # existing branch, even if Git would normally allow a fast-forward.
    if (not _expected_file(sha, path, content, cwd)
            or _git(cwd, 'rev-list', '--parents', '-n', '1', sha) != f'{sha} {base}'
            or _git(cwd, 'diff-tree', '--no-commit-id', '--no-renames', '--name-status', '-r', sha) != f'A\t{path}'):
        raise WorkspaceError('Local commit is not a single new experiment file on the pinned base.')
    _git(cwd, 'push', '--no-follow-tags', '--recurse-submodules=no',
         f'--force-with-lease={ref}:', REPO, f'{sha}:{ref}')
    observed = _read(run_id, base)
    if observed['head_sha'] != sha:
        raise WorkspaceError('Remote branch does not point to the commit that was pushed.')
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
